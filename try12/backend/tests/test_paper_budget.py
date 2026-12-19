"""Run archived opportunities against isolated SQLite books. No paper-account writes."""

import json
import os
from datetime import date, datetime, timedelta

import pytest

from app.core.config import settings
from app.core.paper_budget import STRATEGIES, budget_columns, budget_params
from app.db.models.paper_trade import PaperPosition, StrategySignal
from app.db.models.risk import NoTradeDecision
from app.research.budget_history import ONE, OUT
from app.research.data import lot_size_on
from app.research.pair80 import OUT as PAIR_OUT
from app.runtime.context import using
from app.runtime.live import FrozenUserFlags, params_from_row
from app.services.trading import fills, risk_gate
from app.services.trading.mode_manager import mode_manager
from app.services.trading.paper_engine import paper_engine
from app.services.trading.strategy_runner import strategy_runner
from app.services.trading.wiring import wire_signal_handlers
from app.strategies.base import SignalBus
from app.strategies.strategies import build_strategies
from tests.helpers import (
    FakeInstruments,
    add_closed,
    fake_candidate,
    make_signal,
    make_test_context,
    option_row,
    run,
    seed_config,
)
from tests.test_forward_pipeline import _rows
from tests.test_risk_gate import _phase2


@pytest.fixture
def book(runtime_ctx, sqlite_db, monkeypatch, request):
    capital = getattr(request, "param", 30000)
    monkeypatch.setattr(settings, "PAPER_MAX_RISK_PER_TRADE_PCT", 2.0)
    monkeypatch.setattr(SignalBus, "_handlers", [])
    wire_signal_handlers()
    strategies = build_strategies()
    monkeypatch.setattr(strategy_runner, "_strategies", {"NIFTY": strategies})
    flags = {s.name: s.name in STRATEGIES for s in strategies}
    p = budget_params(
        capital,
        pair_confirmation=request.node.callspec.params.get("version") == "followup"
        if hasattr(request.node, "callspec")
        else False,
    )
    assert not p.validate()
    run(seed_config(sqlite_db, strategy_flags=flags, **budget_columns(capital)))
    rc = make_test_context(
        clock=runtime_ctx.clock,
        market=runtime_ctx.market,
        sessions=sqlite_db,
        user_flags=FrozenUserFlags(flags),
        params=p,
        instruments=FakeInstruments([]),
    )
    with using(rc):
        yield rc


@pytest.mark.parametrize("book", [30000, 80000], indirect=True)
def test_profile_is_preserved_after_startup(book):
    row = run(mode_manager.ensure_config(session_factory=book.sessions))
    p = params_from_row(row)
    assert not p.validate() and not p.partial_exit_enabled
    assert p.max_open_positions == p.max_lots_per_trade == 1
    assert p.capital == book.cfg.capital
    assert p.max_risk_per_trade_pct == 2 and p.max_daily_loss == p.capital * 0.03
    assert p.fixed_fraction_pct == p.open_exposure_cap_pct == 40


def test_budget_includes_charges_and_remaining_daily_loss(book):
    sig = make_signal(sl_pct=0.2, target_pct=0.4)

    def sized(px):
        return _phase2(
            book.sessions,
            fake_candidate(px, bid=px - 0.05, ask=px + 0.05, tick_age_s=1),
            base=12000,
            signal=sig,
        )

    assert sized(40).allowed
    assert sized(45).sizing.binding_clamp == "max_risk_per_trade"
    run(
        add_closed(
            book.sessions, net=-500, at=book.clock.now_utc() - timedelta(minutes=30)
        )
    )
    assert sized(40).code.value == "DAILY_LOSS_CAP"


def _advance(rc, pos, minutes):
    missing = 0
    for raw in minutes:
        bar = raw.copy()
        marks = bar.pop("marks")
        at = datetime.fromisoformat(bar["timestamp"]) + ONE
        rc.clock.set(at + timedelta(seconds=2))
        rc.market.kv["ohlc:26000:ONE_MINUTE"].append(bar)
        rc.market.put_tick("26000", bar["close"])
        quote = marks.get(str(pos.token))
        if quote and quote[0]:
            last, bid, ask, age = quote
            rc.market.put_tick(pos.token, last, bid=bid, ask=ask, age_s=age)
        else:
            missing += 1
            rc.market.drop_price(pos.token)
        run(paper_engine.monitor_once())
        if at.minute % 5 == 0:
            run(strategy_runner._run_underlying("NIFTY", {}, exits_only=True))
        latest = next(t for t in run(_rows(rc, PaperPosition)) if t.id == pos.id)
        if not latest.is_open:
            return latest, missing
    raise AssertionError(f"Archive ends with open position {pos.symbol}")


@pytest.mark.parametrize(
    "book,version",
    [
        (30000, "original"),
        (35000, "original"),
        (40000, "original"),
        (80000, "original"),
        (80000, "followup"),
    ],
    indirect=["book"],
)
def test_archived_budget(book, monkeypatch, version):
    if not (OUT / "windows.json").exists():
        pytest.skip("Generate the archived windows with app.research.budget_history")
    rc = book
    capital = int(rc.cfg.capital)
    if capital == 80000:
        if not (PAIR_OUT / "minutes.json").exists():
            pytest.skip("Generate the pair80 archive first")
        minutes = json.loads((PAIR_OUT / "minutes.json").read_text())
        assert rc.params.current().pair_confirmation == (version == "followup")
    results = []
    attempts = []
    original = risk_gate.evaluate_sizing

    async def record(db, signal, candidate, **kwargs):
        decision = await original(db, signal, candidate, **kwargs)
        c = decision.context or {}
        cost = fills.expected_round_trip_cost(
            c["expected_entry_fill"], candidate.lot_size, 1, rc.params.current()
        )
        attempts.append(
            {
                "symbol": candidate.symbol,
                "planned": round(c["initial_risk_per_lot"] + cost, 2),
                "fees": cost,
                "cost": c["cost_per_lot"],
                "reason": c.get("binding_clamp"),
            }
        )
        return decision

    monkeypatch.setattr(risk_gate, "evaluate_sizing", record)
    for w in json.loads((OUT / "windows.json").read_text()):
        at = datetime.fromisoformat(w["at"])
        if (
            capital == 80000
            and rc.clock.now_ist().date() == at.date()
            and rc.clock.now_ist() > at + timedelta(seconds=2)
        ):
            results.append({"at": w["at"], "opened": 0, "decisions": ["BUSY"]})
            continue
        rc.clock.set(at + timedelta(seconds=2))
        rc.market.kv.clear()
        rc.market.kv["ohlc:26000:ONE_MINUTE"] = list(w["bars"])
        rc.market.put_tick("26000", w["spot"])
        if w["vix"]:
            rc.market.put_tick("26017", w["vix"])
        rc.instruments.rows.clear()
        for token, (exp, strike, kind, ltp, bid, ask, oi, vol, age) in w[
            "quotes"
        ].items():
            rc.instruments.rows.append(
                option_row(
                    strike,
                    date.fromisoformat(exp),
                    kind=kind,
                    token=token,
                    lot_size=lot_size_on(at.date()),
                )
            )
            rc.market.put_tick(
                token, ltp, bid=bid, ask=ask, oi=oi, volume=vol, age_s=age
            )
        attempts.clear()
        old_signals = len(run(_rows(rc, StrategySignal)))
        old_decisions = len(run(_rows(rc, NoTradeDecision)))
        run(strategy_runner.run_cycle("NIFTY"))
        signals = run(_rows(rc, StrategySignal))[old_signals:]
        decisions = [
            r.code
            for r in run(_rows(rc, NoTradeDecision))[old_decisions:]
            if r.code != "STRATEGY_USER_DISABLED"
        ]
        assert not set(decisions).intersection(
            {"UNEXPECTED_ENTRY_ERROR", "REGIME_UNAVAILABLE"}
        )
        opened = [p for p in run(_rows(rc, PaperPosition)) if p.is_open]
        result = {
            "at": w["at"],
            "capital": capital,
            "attempts": attempts.copy(),
            "decisions": decisions,
            "signals": [
                {
                    "name": s.strategy_name,
                    "status": s.status.value,
                    "reason": s.skip_reason,
                    "rejections": s.selection_rejections,
                }
                for s in signals
            ],
            "opened": len(opened),
        }
        if opened:
            (pos,) = opened
            assert pos.lots == 1 and pos.entry_fill_source == "ASK"
            assert attempts[-1]["planned"] <= 0.02 * capital
            result.update(symbol=pos.symbol, price=pos.actual_entry, qty=pos.quantity)
            assert capital == 80000
            closed, missing = _advance(rc, pos, minutes[w["at"]])
            result.update(missing_minutes=missing, strategy=pos.strategy_name)
            assert not closed.is_open
            result.update(
                net=closed.net_pnl,
                charges=closed.statutory_charges,
                brokerage=closed.brokerage,
                exit=closed.actual_exit,
                exit_reason=closed.exit_reason,
                source=closed.exit_fill_source,
            )
        results.append(result)
    assert results
    if version == "original":
        assert all(r["decisions"] or r["signals"] for r in results)
    if capital == 80000:
        assert any(r["opened"] for r in results)
        if os.getenv("EXPORT_PAIR_AUDIT") == "1":
            (PAIR_OUT / f"engine-{version}.json").write_text(
                json.dumps(results, indent=2)
            )
        return
    if os.getenv("EXPORT_BUDGET_AUDIT") == "1":
        (OUT / f"recorded-{capital}.json").write_text(json.dumps(results, indent=2))
