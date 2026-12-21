"""Exercise all three paper books without writing to any running account."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from app.core.paper_budget import budget_columns, budget_params
from app.db.models.paper_trade import PaperPosition, StrategySignal
from app.db.models.risk import NoTradeDecision
from app.runtime.context import using
from app.runtime.live import FrozenUserFlags
from app.services.trading.wiring import wire_signal_handlers
from app.strategies.base import SignalBus
from app.strategies.strategies import build_strategies
from scripts.forward_trial import (
    TRIO,
    Market,
    TrialEngine,
    pe,
    sr,
    strategy_orchestrator,
)
from scripts.momentum_shadow import ShadowEngine, ShadowSelector, audit
from tests.helpers import (
    IST,
    FakeInstruments,
    make_test_context,
    option_row,
    run,
    seed_config,
)
from tests.test_forward_pipeline import EMA, HISTORY, MOM, OPTIONS, _rows, load_market

PM = "AFTERNOON_CONTINUATION"


def afternoon(rc, extra):
    # No option archive on this day. Replay real bars against controlled quotes.
    at = (
        datetime(2026, 9, 3, 13, 30, 2, tzinfo=IST)
        if extra
        else datetime(2026, 9, 7, 12, 30, 2, tzinfo=IST)
    )
    rc.clock.set(at)
    with closing(sqlite3.connect(HISTORY.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        bars = [
            dict(r)
            for r in db.execute(
                """
            SELECT ts AS timestamp, open, high, low, close, volume FROM candles
            WHERE token='99926000' AND ts < ? ORDER BY ts DESC LIMIT 500
        """,
                (at.isoformat()[:16],),
            )
        ][::-1]
    spot = bars[-1]["close"] - (2 if extra else 0)
    rc.market.kv["ohlc:26000:ONE_MINUTE"] = bars
    rc.market.put_tick("26000", spot)
    rc.market.put_tick("26017", 15)
    for offset in [0] if extra else range(-3, 4):
        row = option_row(
            round(spot / 50) * 50 + 50 * offset,
            at.date() + timedelta(days=8),
            kind="PE",
        )
        rc.instruments.rows.append(row)
        px = 105 if extra else 85
        rc.market.put_tick(
            row.token,
            px,
            bid=px - 0.05,
            ask=px + 0.05,
            oi=500000,
            volume=200000,
            age_s=2,
        )


@pytest.mark.parametrize("book", ["current", "trial", "shadow"])
@pytest.mark.parametrize(
    "name,stamp",
    [
        (MOM, "2026-10-14T13:00"),
        (EMA, "2026-10-16T10:00"),
        (MOM, "late:2026-10-14T13:00"),
        (EMA, "late:2026-10-16T10:00"),
        (PM, None),
        (PM, "retry"),
        (PM, "late-pm"),
        (MOM, "wait"),
        (MOM, "repriced"),
        (MOM, "halt"),
        (MOM, "malformed"),
        (MOM, "stale-vix"),
        (PM, "gap"),
        (MOM, "fallback"),
    ],
)
def test_trio_roundtrip(runtime_ctx, sqlite_db, monkeypatch, book, name, stamp):
    if not HISTORY.is_file() or not OPTIONS.is_file():
        pytest.skip("Local archives unavailable")
    trial = book != "current"
    engine = TrialEngine() if trial else pe.paper_engine
    if book == "shadow":
        engine = ShadowEngine()
        monkeypatch.setattr(pe, "option_selector", ShadowSelector())
    monkeypatch.setattr(pe, "paper_engine", engine)
    monkeypatch.setattr(sr, "paper_engine", engine)
    monkeypatch.setattr(SignalBus, "_handlers", [])
    wire_signal_handlers()
    runner = sr.strategy_runner
    strategies = build_strategies("NIFTY")
    monkeypatch.setattr(runner, "_strategies", {"NIFTY": strategies})
    flags = {s.name: s.name in TRIO for s in strategies}
    p = replace(budget_params(80000, pair_confirmation=True), forward_trio=True)
    assert not p.validate()
    run(seed_config(sqlite_db, strategy_flags=flags, **budget_columns(80000)))
    feed = runtime_ctx.market
    rc = make_test_context(
        clock=runtime_ctx.clock,
        market=feed,
        sessions=sqlite_db,
        user_flags=FrozenUserFlags(flags),
        params=p,
        instruments=FakeInstruments([]),
    )
    extra = stamp == "retry"
    fallback = stamp == "fallback"
    if fallback:
        # Recorded put signal. Control premiums so standard strikes exceed
        # risk even after the trial retry. Only OTM2 fits the budget.
        load_market(rc, "2026-10-14T13:00")
        # Simulate the index moving lower after the bar closes. Without this
        # move the plan stop can be tight enough to fit even premium 190.
        close = feed.kv["ohlc:26000:ONE_MINUTE"][-1]["close"]
        atm = round(close / 50) * 50
        feed.put_tick("26000", close - 28)
        for row in rc.instruments.rows:
            px = 80 if row.strike == atm - 100 else 190
            feed.put_tick(
                row.token,
                px,
                bid=px - 0.05,
                ask=px + 0.05,
                oi=500000,
                volume=200000,
                age_s=2,
            )
    elif stamp == "gap":
        afternoon(rc, False)
        bars = feed.kv["ohlc:26000:ONE_MINUTE"]
        bars[:] = [b for b in bars if not b["timestamp"].startswith("2026-09-07T09:20")]
    elif stamp in ("malformed", "stale-vix"):
        load_market(rc, "2026-10-14T13:00")
        if stamp == "malformed":
            bar = feed.kv["ohlc:26000:ONE_MINUTE"][-1]
            bar["open"] = bar["high"] + 1
        else:
            feed.put_tick("26017", 15, age_s=90)
    elif stamp in ("wait", "halt", "repriced"):
        load_market(rc, "2026-10-14T13:00")
        original = pe.risk_gate.enter

        async def wait_for_lock(*args, **kwargs):
            if stamp == "halt":
                async def halted():
                    return True, "test halt during selection"
                from app.services.trading.mode_manager import mode_manager
                monkeypatch.setattr(mode_manager, "kill_switch_state", halted)
            elif stamp == "repriced":
                for key, tick in feed.kv.items():
                    if key.startswith("tick:") and tick.get("best_ask"):
                        tick["best_ask"] += 1
            else:
                rc.clock.advance(seconds=65)
            return await original(*args, **kwargs)

        monkeypatch.setattr(pe.risk_gate, "enter", wait_for_lock)
    elif stamp == "late-pm":
        afternoon(rc, False)
        rc.clock.advance(seconds=2400)
        for key, quote in feed.kv.items():
            if key.startswith("tick:"):
                quote["ts"] = rc.clock.now_utc().isoformat()
    elif stamp and not extra:
        load_market(rc, stamp.removeprefix("late:"))
        if stamp.startswith("late:"):
            rc.clock.advance(seconds=2400)
            for key, quote in feed.kv.items():
                if key.startswith("tick:"):
                    quote["ts"] = rc.clock.now_utc().isoformat()
    else:
        afternoon(rc, extra)
    if trial:
        rc = replace(rc, market=Market(feed))
    with using(rc):
        run(runner.run_cycle("NIFTY"))
        signals = run(_rows(rc, StrategySignal))
        blocked = [
            (d.code, d.reason)
            for d in run(_rows(rc, NoTradeDecision))
            if d.code != "STRATEGY_USER_DISABLED"
        ]
        if stamp in ("gap", "malformed", "stale-vix"):
            assert not signals and not run(_rows(rc, PaperPosition))
            clue = {"gap": "09:20", "malformed": "delayed entry", "stale-vix": "VIX quote"}[stamp]
            assert any(clue in reason for _, reason in blocked), blocked
            return
        if stamp in ("wait", "halt", "repriced"):
            assert not run(_rows(rc, PaperPosition))
            expected = "KILL_SWITCH" if stamp == "halt" else "QUOTE_STALE"
            assert len(signals) == 1 and any(code == expected for code, _ in blocked)
            return
        if stamp and stamp.startswith("late"):
            assert not signals and not run(_rows(rc, PaperPosition))
            assert any("delayed entry" in reason for _, reason in blocked)
            return
        assert len(signals) == 1 and signals[0].strategy_name == name, blocked
        positions = run(_rows(rc, PaperPosition))
        if (extra and not trial) or (fallback and book != "shadow"):
            assert not positions and any(
                code == "SIZED_TO_ZERO" for code, _ in blocked
            ), blocked
            return
        assert len(positions) == 1, (signals[0].skip_reason, blocked)
        pos = positions[0]
        regime = strategy_orchestrator.current_regime_v2("NIFTY")
        retry_eligible = bool(regime and regime.data_ok and regime.vol == "NORMAL")
        assert bool(pos.entry_indicators.get("trial_retry")) == (
            extra or (fallback and retry_eligible)
        )
        assert bool(pos.entry_indicators.get("momentum_fallback")) == fallback
        if fallback:
            assert pos.strike == atm - 100 and pos.option_type == "PE"
        assert (
            signals[0].trade_id == pos.id and pos.signal_id == signals[0].id and pos.token == signals[0].suggested_token
        )
        assert pos.entry_fill_source == "ASK" and pos.is_open and pos.lots == 1
        assert pos.trade_amount_used <= 32000
        rc.clock.advance(seconds=10)
        plan = pos.exit_plan
        feed.put_tick("26000", plan["spot_target"] or plan["spot_stop"])
        px = pos.actual_entry + (4 if plan["spot_target"] else -1)
        feed.put_tick(pos.token, px, bid=px - 0.05, ask=px + 0.05)
        run(engine.monitor_once())
        (closed,) = run(_rows(rc, PaperPosition))
        assert not closed.is_open and closed.exit_fill_source == "BID"
        assert closed.sizing_detail["entry_quote"]["best_ask"] <= pos.actual_entry
        assert closed.sizing_detail["exit_quote"]["best_bid"] >= closed.actual_exit
        assert closed.brokerage == 40 and closed.statutory_charges > 0
        assert closed.net_pnl == round(
            closed.gross_pnl - 40 - closed.statutory_charges, 2
        )
        assert runner.find_strategy("NIFTY", name).open_positions == 0
        if book == "shadow":

            async def read_audit():
                async with sqlite_db() as db:
                    return await audit(db)

            report = run(read_audit())
            assert report["attempts"] == report["entries"] == int(fallback)
            assert report["closed_net"] == (closed.net_pnl if fallback else 0)
        print(
            name,
            book,
            pos.symbol,
            pos.actual_entry,
            closed.exit_reason,
            closed.net_pnl,
        )
