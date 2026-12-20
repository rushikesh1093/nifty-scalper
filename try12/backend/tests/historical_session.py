"""Offline historical paper replay. Invoke explicitly with pytest under tests/conftest.py."""

import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.core.paper_budget import budget_columns, budget_params
from app.db.models.paper_trade import PaperPosition, StrategySignal, TradingConfig
from app.db.models.risk import CycleStats, NoTradeDecision
from app.runtime.context import using
from app.runtime.live import FrozenUserFlags
from app.services.trading.wiring import wire_signal_handlers
from app.strategies.base import SignalBus
from app.strategies.strategies import build_strategies
from scripts.forward_trial import TRIO, Market, TrialEngine, pe, sr
from tests.helpers import (
    IST,
    FakeInstruments,
    make_test_context,
    option_row,
    run,
    seed_config,
)
from tests.test_forward_pipeline import HISTORY, OPTIONS, _rows

OUT = Path(__file__).resolve().parents[1] / "logs"


def load(day):
    start = datetime.fromisoformat(day + "T09:15").replace(tzinfo=IST)
    bars = []
    vix = {}
    quotes = defaultdict(list)
    if day == "2026-12-16":
        rows = json.loads((OUT / "replay-dec16-bars.json").read_text())
    else:
        with closing(sqlite3.connect(HISTORY.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            rows = [
                dict(r)
                for r in db.execute(
                    "select substr(token,4) token,ts,open,high,low,close,volume from candles where token in ('99926000','99926017') and ts>=? and ts<? order by ts",
                    ((start.date() - timedelta(days=6)).isoformat(), day + "T15:30"),
                )
            ]
    for row in rows:
        dt = datetime.fromisoformat(row.pop("ts")).replace(tzinfo=IST)
        if dt.weekday() > 4 or not "09:15" <= dt.strftime("%H:%M") < "15:30":
            continue
        if row.pop("token") == "26000":
            bars.append(dict(row, timestamp=dt.isoformat()))
        else:
            vix[dt] = row["close"]
    with closing(sqlite3.connect(OPTIONS.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        for q in db.execute(
            "select * from opt_min where underlying='NIFTY' and minute between ? and ? order by minute,strike,opt",
            (day + "T09:15", day + "T15:29"),
        ):
            quotes[q["minute"]].append(q)
    return start, bars, vix, quotes


def ist(dt):
    if dt:
        return (
            (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc))
            .astimezone(IST)
            .isoformat()
        )


@pytest.mark.parametrize(
    "day", ["2026-12-16-ticks", "2026-12-16", "2026-10-14", "2026-10-16"]
)
@pytest.mark.parametrize("book", ["current", "trial", "shadow"])
def test_session(runtime_ctx, sqlite_db, monkeypatch, day, book):
    variant = day
    tick_mode = day.endswith("-ticks")
    day = day[:10]
    trial = book != "current"
    engine = TrialEngine() if trial else pe.PaperEngine()
    if book == "shadow":
        from scripts.momentum_shadow import ShadowEngine, ShadowSelector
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
    params = replace(budget_params(80000, pair_confirmation=True), forward_trio=True)
    assert not params.validate()
    run(seed_config(sqlite_db, strategy_flags=flags, **budget_columns(80000)))
    feed = runtime_ctx.market
    rc = make_test_context(
        clock=runtime_ctx.clock,
        market=Market(feed) if trial else feed,
        sessions=sqlite_db,
        user_flags=FrozenUserFlags(flags),
        params=params,
        instruments=FakeInstruments([]),
    )
    start, bars, vix, quotes = load(day)
    history = [b for b in bars if b["timestamp"][:10] < day]
    today = {b["timestamp"][:16]: b for b in bars if b["timestamp"][:10] == day}
    assert len(history) >= 500
    if day == "2026-12-16":
        assert len(today) == len(quotes) == 375

    timeline = defaultdict(list)
    anchor = start.replace(hour=12, minute=20, second=2)
    if tick_mode:
        chain = json.loads((OUT / "replay-dec16-chain.json").read_text())
        for tick in json.loads((OUT / "replay-dec16-ticks.json").read_text()):
            ts = datetime.fromisoformat(tick["ts"]).replace(tzinfo=IST)
            if ts > anchor:
                timeline[
                    ts.replace(microsecond=0)
                    + timedelta(seconds=int(bool(ts.microsecond)))
                ].append(tick)

    def apply_ticks(rows, now):
        for tick in rows:
            ts = datetime.fromisoformat(tick["ts"]).replace(tzinfo=IST)
            assert ts <= now
            feed.put_tick(
                tick["token"],
                tick["ltp"],
                bid=tick["best_bid"] or 0,
                ask=tick["best_ask"] or 0,
                oi=tick["oi"],
                volume=tick["volume"],
                age_s=(now - ts).total_seconds(),
            )

    async def simulate():
        tick_checks = 0
        last = {}
        holding = False
        for i in range(375):
            dt = start + timedelta(minutes=i)
            key = dt.isoformat()[:16]
            now = dt + timedelta(minutes=1, seconds=2)
            if holding:
                for sec in range(59, 0, -1):
                    at = now - timedelta(seconds=sec)
                    rc.clock.set(at)
                    last.update({t["token"]: t for t in timeline[at]})
                    apply_ticks(last.values(), at)
                    await engine.monitor_once()
                    tick_checks += 1
            rc.clock.set(now)
            if key in today:
                history.append(today[key])
                feed.put_tick("26000", today[key]["close"], age_s=2)
            else:
                feed.drop_price("26000")
            feed.kv["ohlc:26000:ONE_MINUTE"] = history[-500:]
            if dt in vix:
                feed.put_tick("26017", vix[dt], age_s=2)
            else:
                feed.drop_price("26017")
            for row in rc.instruments.rows:
                feed.drop_price(row.token)
            rc.instruments.rows.clear()
            for q in quotes.get(key, []):
                row = option_row(
                    q["strike"],
                    date.fromisoformat(q["expiry"]),
                    kind=q["opt"],
                    token=q["token"],
                )
                row.symbol = q["symbol"]
                rc.instruments.rows.append(row)
                feed.put_tick(
                    row.token,
                    q["ltp"],
                    bid=q["bid"] or 0,
                    ask=q["ask"] or 0,
                    oi=q["oi"],
                    volume=q["volume_cum"],
                    age_s=2,
                )
            if tick_mode and now == anchor:
                apply_ticks(chain, now)
                last.update(
                    {t["token"]: t for t in chain if t["token"] in ("26000", "58665")}
                )
            if holding:
                last.update({t["token"]: t for t in timeline[now]})
                apply_ticks(last.values(), now)
                tick_checks += 1
            await engine.monitor_once()
            await runner.run_cycle("NIFTY")
            if tick_mode and (now == anchor or holding):
                active = [p.token for p in await _rows(rc, PaperPosition) if p.is_open]
                if now == anchor:
                    assert active == ["58665"], active
                holding = bool(active)
        stats = await _rows(rc, CycleStats)
        signals = await _rows(rc, StrategySignal)
        trades = await _rows(rc, PaperPosition)
        decisions = await _rows(rc, NoTradeDecision)
        (cfg,) = await _rows(rc, TradingConfig)
        report = {
            "day": day,
            "extra_monitor_window_seconds": tick_checks,
            "book": book,
            "capital": cfg.capital,
            "used": cfg.used_capital,
            "minutes": 375,
            "spot": len(today),
            "vix": sum(dt.date() == start.date() for dt in vix),
            "option_minutes": len(quotes),
            "quotes": sum(map(len, quotes.values())),
            "cycles": sum(s.candles_evaluated for s in stats),
            "evaluations": sum(s.strategies_evaluated for s in stats),
            "decisions": Counter(d.code for d in decisions),
            "signals": [
                {
                    "id": s.id,
                    "time": ist(s.signal_time),
                    "strategy": s.strategy_name,
                    "status": s.status,
                    "token": s.suggested_token,
                    "symbol": s.suggested_symbol,
                    "skip": s.skip_reason,
                    "rejections": s.selection_rejections,
                }
                for s in signals
            ],
            "trades": [
                {
                    "signal": t.signal_id,
                    "symbol": t.symbol,
                    "entry_time": ist(t.entry_time),
                    "exit_time": ist(t.exit_time),
                    "qty": t.quantity,
                    "entry": t.actual_entry,
                    "exit": t.actual_exit,
                    "source": [t.entry_fill_source, t.exit_fill_source],
                    "reason": t.exit_reason,
                    "retry": bool(t.entry_indicators.get("trial_retry")),
                    "plan": t.exit_plan,
                    "gross": t.gross_pnl,
                    "brokerage": t.brokerage,
                    "charges": t.statutory_charges,
                    "net": t.net_pnl,
                }
                for t in trades
            ],
        }
        OUT.mkdir(exist_ok=True)
        (OUT / f"session-{variant}-{book}.json").write_text(
            json.dumps(report, indent=2, default=str)
        )
        assert report["evaluations"] and cfg.capital == 80000 and cfg.used_capital == 0
        assert len(trades) <= 2
        for t in trades:
            assert (
                not t.is_open
                and t.entry_time < t.exit_time
                and t.trade_amount_used <= 32000
                and t.lots == 1
            )
            assert any(
                s.trade_id == t.id and s.id == t.signal_id and s.suggested_token == t.token for s in signals
            )
            assert t.net_pnl == round(
                t.gross_pnl - t.brokerage - t.statutory_charges, 2
            )
            assert runner.find_strategy("NIFTY", t.strategy_name).open_positions == 0

    with using(rc):
        run(simulate())
