"""Offline paper pipeline. Recorded closed bars and minute snapshots, isolated SQLite.
No synthetic signals, indicator overrides, mocked selector or risk bypasses.
"""
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
import sqlite3

import pytest
from sqlalchemy import select

from app.core.trading_params import TradingParams
from app.db.models.paper_trade import DailyPnLSummary, PaperPosition, SignalStatus, StrategySignal
from app.db.models.risk import CycleStats, NoTradeDecision
from app.runtime.context import using
from app.runtime.live import FrozenUserFlags
from app.services.metrics.strategy_report import load_closed
from app.services.trading.paper_engine import paper_engine
from app.services.trading.strategy_runner import strategy_runner
from app.services.trading.wiring import wire_signal_handlers
from app.strategies.base import SignalBus
from app.strategies.strategies import build_strategies
from tests.helpers import FakeInstruments, IST, make_test_context, option_row, run, seed_config

BACKEND = Path(__file__).resolve().parents[1]
HISTORY = BACKEND.parents[1] / "research/nifty_history.db"
OPTIONS = BACKEND / "backups/options_archive.db"
MOM = "MOMENTUM_BURST"
EMA = "EMA_RSI_PULLBACK_15M"


def recorded_window(at):
    if not HISTORY.is_file() or not OPTIONS.is_file():
        pytest.skip("Requires the local NIFTY candle and minute quote archives")
    cutoff = at.isoformat(timespec="minutes")[:16]
    prior = (at - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M")
    with closing(sqlite3.connect(HISTORY.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        bars = [dict(r) for r in db.execute("""
            SELECT ts AS timestamp, open, high, low, close, volume FROM candles
            WHERE token='99926000' AND ts < ? ORDER BY ts DESC LIMIT 500
        """, (cutoff,))][::-1]
        vix = db.execute("SELECT close FROM candles WHERE token='99926017' AND ts < ? "
                         "ORDER BY ts DESC LIMIT 1", (cutoff,)).fetchone()[0]
        spot = db.execute("SELECT open FROM candles WHERE token='99926000' AND ts=?",
                          (at.replace(second=0).isoformat(),)).fetchone()[0]
    with closing(sqlite3.connect(OPTIONS.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        quotes = [dict(r) for r in db.execute("""
            SELECT token, strike, expiry, opt, ltp, bid, ask, oi, volume_cum FROM opt_min
            WHERE underlying='NIFTY' AND minute=? ORDER BY strike, opt
        """, (prior,))]
    assert quotes and len(bars) == 500 and bars[-1]["timestamp"].startswith(prior)
    return bars, vix, spot, quotes


@pytest.fixture
def cycle(runtime_ctx, fake_redis, sqlite_db, monkeypatch):
    monkeypatch.setattr(SignalBus, "_handlers", [])
    wire_signal_handlers()
    strategies = build_strategies()
    monkeypatch.setattr(strategy_runner, "_strategies", {"NIFTY": strategies})
    flags = {s.name: s.name in (MOM, EMA) for s in strategies}
    p = TradingParams(momentum_2r=True, ema_rsi_morning_only=True, capital=21000,
                      max_trades_per_day=3, max_open_positions=2, max_lots_per_trade=3,
                      max_daily_loss=5000, max_daily_loss_pct=24, fixed_fraction_pct=100,
                      open_exposure_cap_pct=100, max_risk_per_trade_pct=12.5,
                      losing_streak_halt_n=2, strategy_streak_halt_n=2,
                      post_loss_cooldown_minutes=15)
    run(seed_config(sqlite_db, strategy_flags=flags, capital=p.capital,
                    max_daily_loss=p.max_daily_loss, max_daily_loss_pct=p.max_daily_loss_pct,
                    max_lots_per_trade=p.max_lots_per_trade, max_trades_per_day=p.max_trades_per_day,
                    fixed_fraction_pct=p.fixed_fraction_pct, open_exposure_cap_pct=p.open_exposure_cap_pct))
    instruments = FakeInstruments([])
    rc = make_test_context(clock=runtime_ctx.clock, market=fake_redis, sessions=sqlite_db,
                           user_flags=FrozenUserFlags(flags), params=p, instruments=instruments)
    with using(rc):
        yield rc


async def _rows(rc, model):
    async with rc.sessions() as db:
        return (await db.execute(select(model).order_by(model.id))).scalars().all()


def load_market(rc, stamp, *, stale=False):
    at = datetime.fromisoformat(stamp).replace(tzinfo=IST, second=2)
    rc.clock.set(at)
    bars, vix, spot, quotes = recorded_window(at)
    rc.market.kv["ohlc:26000:ONE_MINUTE"] = bars
    rc.market.put_tick("26000", spot)
    rc.market.put_tick("26017", vix)
    rc.instruments.rows.clear()
    for q in quotes:
        token = str(q["token"])
        row = option_row(q["strike"], date.fromisoformat(q["expiry"]), kind=q["opt"], token=token)
        rc.instruments.rows.append(row)
        # Minute snapshots have no sub-minute timestamp. Treat as the prior minute close.
        rc.market.put_tick(token, q["ltp"], bid=q["bid"], ask=q["ask"], oi=q["oi"],
                           volume=q["volume_cum"], age_s=90 if stale else 2)


def enter(rc, stamp, *, stale=False):
    load_market(rc, stamp, stale=stale)
    run(strategy_runner.run_cycle("NIFTY"))
    decisions = [(r.code, r.reason) for r in run(_rows(rc, NoTradeDecision))
                 if r.code != "STRATEGY_USER_DISABLED"]
    signals = run(_rows(rc, StrategySignal))
    stats = run(_rows(rc, CycleStats))
    print(stamp, decisions, [(r.strategy_name, r.status, r.skip_reason, r.selection_rejections)
                             for r in signals])
    assert len(stats) == 1 and stats[0].strategies_evaluated == 2, decisions
    assert stats[0].signals_emitted == len(signals) == 1, decisions
    return signals[0], run(_rows(rc, PaperPosition))


@pytest.mark.parametrize("stamp,name,kind,exit_reason", [
    ("2026-10-14T13:00", MOM, "PE", "TARGET"),
    ("2026-10-16T10:05", MOM, "CE", "SPOT_SL"),
    ("2026-10-16T10:00", EMA, "CE", "SPOT_SL"),
    ("2026-10-21T11:00", EMA, "PE", "EOD"),
])
def test_forward_pipeline(cycle, stamp, name, kind, exit_reason):
    rc = cycle
    signal, positions = enter(rc, stamp)
    assert signal.strategy_name == name and signal.status == SignalStatus.SELECTED, signal.skip_reason
    (pos,) = positions
    assert pos.is_open and pos.signal_id == signal.id and pos.option_type == kind
    assert signal.suggested_token == pos.token and pos.entry_fill_source == "ASK"
    assert pos.lot_size == 65 and 1 <= pos.lots <= 3 and pos.quantity == pos.lots * 65
    assert pos.trade_amount_used <= rc.cfg.capital
    assert pos.initial_risk * pos.quantity <= rc.cfg.capital * 0.125
    plan = pos.exit_plan
    if name == MOM:
        dist = abs(plan["spot_entry"] - plan["spot_stop"])
        assert dist >= 20 and abs(plan["spot_target"] - plan["spot_entry"]) == pytest.approx(2 * dist)
    else:
        assert plan["spot_target"] is None and rc.clock.now_ist().time() < time(11, 30)
    # Controlled exit ticks exercise the production monitor independently of performance.
    rc.clock.advance(seconds=10)
    spot = plan["spot_entry"]
    if exit_reason == "EOD":
        rc.clock.set(rc.clock.now_ist().replace(hour=15, minute=15))
    else:
        spot = plan["spot_target" if exit_reason == "TARGET" else "spot_stop"]
    price = pos.actual_entry + (5 if exit_reason == "TARGET" else -1)
    rc.market.put_tick("26000", spot)
    rc.market.put_tick(pos.token, price, bid=price-0.05, ask=price+0.05)
    run(paper_engine.monitor_once())
    (closed,) = run(_rows(rc, PaperPosition))
    print(name, pos.symbol, pos.lots, pos.actual_entry, closed.exit_reason, closed.actual_exit)
    assert not closed.is_open and closed.exit_reason == exit_reason
    assert closed.exit_fill_source == "BID" and closed.actual_exit <= price-0.05
    assert closed.net_pnl is not None and closed.r_multiple_net is not None
    assert closed.statutory_charges > 0 and closed.brokerage > 0
    assert strategy_runner.find_strategy("NIFTY", name).open_positions == 0
    (summary,) = run(_rows(rc, DailyPnLSummary))
    assert summary.total_trades == 1 and summary.net_pnl == pytest.approx(closed.net_pnl, abs=0.01)

    async def report():
        async with rc.sessions() as db:
            return await load_closed(db, rc.run_id)

    (trade,) = run(report())
    assert trade["strategy"] == name and trade["r_net"] is not None


def test_stale_chain_cannot_open(cycle):
    signal, positions = enter(cycle, "2026-10-14T13:00", stale=True)
    assert signal.status == SignalStatus.SKIPPED and not positions
    assert signal.selection_rejections.get("QUOTE_STALE")


def test_second_signal_cannot_double_up_on_an_open_call(cycle):
    first, (pos,) = enter(cycle, "2026-10-16T10:00")
    assert first.strategy_name == EMA and pos.is_open and pos.option_type == "CE"
    assert replay_minutes(cycle, pos, 4).is_open
    load_market(cycle, "2026-10-16T10:05")
    run(paper_engine.monitor_once())
    run(strategy_runner.run_cycle("NIFTY"))
    _, second = run(_rows(cycle, StrategySignal))
    assert second.strategy_name == MOM and second.status == SignalStatus.SKIPPED
    assert "open CE" in second.skip_reason
    (still_open,) = run(_rows(cycle, PaperPosition))
    assert still_open.id == pos.id and still_open.is_open
    assert strategy_runner.find_strategy("NIFTY", MOM).open_positions == 0


def replay_minutes(rc, pos, minutes):
    """Pair each closed index minute with that contract's recorded option quote."""
    start = rc.clock.now_ist().replace(second=0, microsecond=0)
    with closing(sqlite3.connect(HISTORY.as_uri() + "?mode=ro", uri=True)) as history, \
            closing(sqlite3.connect(OPTIONS.as_uri() + "?mode=ro", uri=True)) as options:
        history.row_factory = sqlite3.Row
        bars = history.execute("""
            SELECT ts AS timestamp, open, high, low, close, volume FROM candles
            WHERE token='99926000' AND ts >= ? ORDER BY ts LIMIT ?
        """, (start.isoformat(), minutes)).fetchall()
        for i, bar in enumerate(bars):
            at = start + timedelta(minutes=i)
            assert bar["timestamp"] == at.isoformat()
            quote = options.execute("""
                SELECT ltp, bid, ask FROM opt_min WHERE symbol=? AND minute=?
            """, (pos.symbol, at.strftime("%Y-%m-%dT%H:%M"))).fetchone()
            rc.clock.set(at + timedelta(minutes=1, seconds=2))
            rc.market.kv["ohlc:26000:ONE_MINUTE"].append(dict(bar))
            rc.market.put_tick("26000", bar["close"])
            if quote:
                ltp, bid, ask = quote
                rc.market.put_tick(pos.token, ltp, bid=bid, ask=ask, age_s=2)
            else:
                # The option archive has gaps. Let the engine handle missing
                # prices while the index and trailing stop continue to move.
                rc.market.drop_price(pos.token)
            run(paper_engine.monitor_once())
            if rc.clock.now_ist().minute % 5 == 0:
                run(strategy_runner._run_underlying("NIFTY", {}, exits_only=True))
            (latest,) = run(_rows(rc, PaperPosition))
            if not latest.is_open:
                return latest
    return latest


@pytest.mark.parametrize("stamp,kind", [("2026-10-14T13:00", "PE"), ("2026-10-16T10:05", "CE")])
def test_momentum_hits_2r_with_recorded_spot_and_option_prices(cycle, stamp, kind):
    _, (pos,) = enter(cycle, stamp)
    result = replay_minutes(cycle, pos, 15)
    print("Recorded", result.symbol, result.actual_entry, result.actual_exit, result.exit_reason)
    assert result.option_type == kind and result.exit_reason == "TARGET"
    assert result.exit_fill_source == "BID" and result.r_multiple_net is not None


def test_ema_trails_then_closes_on_a_completed_reversal_bar(cycle):
    _, (pos,) = enter(cycle, "2026-10-16T10:00")
    trailed = replay_minutes(cycle, pos, 10)
    assert trailed.is_open and trailed.exit_plan["spot_stop"] > pos.exit_plan["spot_stop"]
    # Inject a reversal at the next bar close to test the bar-exit handler.
    start = cycle.clock.now_ist().replace(second=0)
    candles = cycle.market.kv["ohlc:26000:ONE_MINUTE"]
    for i in range(5):
        px = candles[-1]["close"]
        candles.append(dict(timestamp=(start+timedelta(minutes=i)).isoformat(),
                            open=px, high=px+1, low=px-41, close=px-40, volume=0))
    cycle.clock.set(start + timedelta(minutes=5, seconds=2))
    cycle.market.put_tick("26000", candles[-1]["close"])
    cycle.market.put_tick(pos.token, 80, bid=79.95, ask=80.05)
    run(strategy_runner._run_underlying("NIFTY", {}, exits_only=True))
    (closed,) = run(_rows(cycle, PaperPosition))
    assert closed.exit_reason == "ST_FLIP" and closed.exit_fill_source == "BID"
    assert not closed.is_open and closed.r_multiple_net is not None


def test_ema_put_with_recorded_prices_and_quote_gaps(cycle):
    signal, (pos,) = enter(cycle, "2026-10-21T11:00")
    assert signal.strategy_name == EMA and pos.option_type == "PE"
    result = replay_minutes(cycle, pos, 255)
    print("Recorded", result.symbol, result.actual_entry, result.actual_exit, result.exit_reason)
    assert not result.is_open and result.exit_reason == "SPOT_SL"
    assert result.exit_plan["spot_stop"] < pos.exit_plan["spot_stop"]
    assert result.exit_fill_source == "BID" and result.r_multiple_net is not None
