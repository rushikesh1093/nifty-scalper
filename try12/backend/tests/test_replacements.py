"""Isolated NIFTY runner → selector → paper book → monitor for each new rule."""
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app.db.models.paper_trade import PaperPosition, SignalStatus, StrategySignal
from app.db.models.risk import NoTradeDecision
from app.runtime.context import using
from app.runtime.live import DbUserFlags, FrozenUserFlags, run_config_from
from app.services.market_data.prev_session import PrevSession
from app.services.trading.paper_engine import paper_engine
from app.services.trading.strategy_runner import strategy_runner
from app.strategies.names import EXPERIMENTS, PAPER_NAMES, PAPER_REPLACEMENTS, paper_flags
from app.strategies.strategies import build_strategies
from tests.helpers import option_row, run
from tests.test_forward_pipeline import _rows, cycle, load_market, replay_minutes  # noqa: F401
from tests.test_three_strategies import OPEN, expand


def test_no_inherited_permissions():
    saved = {name: True for name in PAPER_REPLACEMENTS}
    flags = paper_flags(saved)
    assert len(flags) == len(PAPER_NAMES) == 8
    assert not EXPERIMENTS.intersection(k for k, v in flags.items() if v)
    assert set(flags).isdisjoint(saved)
    actual = DbUserFlags(None, SimpleNamespace(strategy_flags=saved)).current()
    assert all(actual[n] is False for n in (*EXPERIMENTS, *PAPER_REPLACEMENTS))
    assert paper_flags({"LOWER_HIGH": True})["LOWER_HIGH"] is True
    assert paper_flags({"LOWER_HIGH": "false"})["LOWER_HIGH"] is False


def test_paper_snapshot_preserves_flags_for_replay():
    saved = {name: True for name in PAPER_REPLACEMENTS}
    saved.update(CPR_VWAP=False, FIRST_CANDLE_BREAKOUT=False, LOWER_HIGH=True)
    row = SimpleNamespace(strategy_flags=saved, mode="PAPER", capital=21000,
                          max_trades_per_day=3, max_open_positions=2, max_lots_per_trade=3,
                          max_daily_loss=1000, max_daily_loss_pct=5, square_off_time="15:15")
    snapshot = run_config_from(row).user_strategy_flags
    assert snapshot == DbUserFlags(None, row).current()
    assert set(snapshot) == {s.name for s in build_strategies()}
    assert {k for k, on in snapshot.items() if on} == {
        "MOMENTUM_BURST", "EMA_RSI_PULLBACK_15M", "LOWER_HIGH"}


def example(name):
    # 5m bars, before expansion to the 1m feed. Prior low 22000, close 22050.
    if name == "FAILED_GAP_DOWN":
        return [(21970, 21990, 21950, 21980)] * 3 + [(21980, 22020, 21975, 22015)]
    if name == "PRIOR_CLOSE_LOSS":
        return [(22100, 22105, 22065, 22080)] * 2 + [
            (22080, 22082, 22030, 22040), (22040, 22044, 22005, 22010)]
    if name == "LOWER_HIGH":
        return [(22100, 22140, 22000, 22040)] * 9 + [
            (22040, 22050, 22020, 22030), (22030, 22060, 22015, 22050),
            (22050, 22055, 21990, 22000)]
    assert name == "AFTERNOON_CONTINUATION"
    return ([(22100, 22150, 21980, 22020)] * 30
            + [(22020, 22030, 22000, 22015)] * 6 + [(22015, 22020, 21980, 21985)])


def prepare(rc, name):
    rows = expand(example(name), 5)
    rc.clock.set(OPEN + timedelta(minutes=len(rows), seconds=2))
    spot = rows[-1]["close"]
    strat = strategy_runner.find_strategy("NIFTY", name)
    strat.set_prev_session(OPEN.date(), PrevSession(date(2026, 8, 31), 22150, 22000, 22050, "test"))
    rc.market.kv["ohlc:26000:ONE_MINUTE"] = rows
    rc.market.put_tick("26000", spot)
    rc.market.put_tick("26017", 15)
    for kind in ("CE", "PE"):
        contract = option_row(round(spot / 50) * 50, date(2026, 9, 8), kind=kind)
        rc.instruments.rows.append(contract)
        rc.market.put_tick(contract.token, 100, bid=99.95, ask=100.05, oi=250000, volume=30000)
    return strat, rows


@pytest.mark.parametrize("name", sorted(EXPERIMENTS))
@pytest.mark.parametrize("exit_case", ["stop", "profit_or_close", "premium"])
def test_replacement_pipeline(cycle, name, exit_case):
    flags = {s.name: s.name == name for s in build_strategies()}
    rc = replace(cycle, user_flags=FrozenUserFlags(flags))
    with using(rc):
        strat, rows = prepare(rc, name)
        run(strategy_runner.run_cycle("NIFTY"))
        positions = run(_rows(rc, PaperPosition))
        assert len(positions) == 1, [(r.code, r.reason) for r in run(_rows(rc, NoTradeDecision))
                                     if r.code != "STRATEGY_USER_DISABLED"]
        pos = positions[0]
        (sig,) = run(_rows(rc, StrategySignal))
        assert pos.strategy_name == sig.strategy_name == name and sig.status == SignalStatus.SELECTED
        assert pos.is_open and pos.signal_id == sig.id and pos.entry_fill_source == "ASK"
        assert pos.option_type == ("CE" if name == "FAILED_GAP_DOWN" else "PE")
        assert 0 < pos.initial_risk * pos.quantity <= 2625
        plan = pos.exit_plan
        spot, premium = plan["spot_entry"], 105
        assert abs(spot - plan["spot_stop"]) >= 20
        rc.clock.advance(seconds=10)
        if exit_case == "stop":
            spot, reason = plan["spot_stop"], "SPOT_SL"
        elif exit_case == "premium":
            premium, reason = pos.stop_loss - 1, "SL"
        elif name == "FAILED_GAP_DOWN":
            spot, reason = plan["spot_target"], "TARGET"
            assert spot == pytest.approx(3 * plan["spot_entry"] - 2 * plan["spot_stop"])
        else:
            assert plan["spot_target"] is None
            rc.clock.set(rc.clock.now_ist().replace(hour=15, minute=15))
            reason = "EOD"
        rc.market.put_tick("26000", spot)
        rc.market.put_tick(pos.token, premium, bid=premium-.05, ask=premium+.05)
        run(paper_engine.monitor_once())
        (closed,) = run(_rows(rc, PaperPosition))
        assert not closed.is_open and closed.exit_reason == reason
        assert closed.exit_fill_source == "BID" and closed.net_pnl is not None
        assert closed.statutory_charges > 0 and strat.open_positions == 0
        restored = type(strat)()
        restored.restore_day([closed])
        assert restored._traded_day == OPEN.date()
        assert run(restored.evaluate(rows, {})) is None


@pytest.mark.parametrize("name", sorted(EXPERIMENTS))
def test_no_signal_on_partial_missing_or_repeated_bars(cycle, name):
    strat, rows = prepare(cycle, name)
    assert run(strat.evaluate(rows[:-1], {})) is None
    assert run(strat.evaluate(rows, {})) is not None
    assert run(strat.evaluate(rows, {})) is None
    other = type(strat)()
    other.set_prev_session(OPEN.date(), strat._prev)
    assert run(other.evaluate(rows[:2] + rows[3:], {})) is None
    if strat.NEEDS_PREV_SESSION:
        assert run(type(strat)().evaluate(rows, {})) is None


@pytest.mark.parametrize("name,stamp", [
    ("AFTERNOON_CONTINUATION", "2026-10-12T13:15"),
    ("LOWER_HIGH", "2026-10-12T10:30"),
    ("LOWER_HIGH", "2026-10-21T11:10"),
    ("PRIOR_CLOSE_LOSS", "2026-10-12T09:45"),
])
def test_recorded_option_chain(cycle, name, stamp):
    flags = {n: n == name for n in PAPER_NAMES}
    rc = replace(cycle, user_flags=DbUserFlags(None, SimpleNamespace(strategy_flags=flags)))
    with using(rc):
        load_market(rc, stamp)
        run(strategy_runner.run_cycle("NIFTY"))
        signals = run(_rows(rc, StrategySignal))
        positions = run(_rows(rc, PaperPosition))
        if name == "PRIOR_CLOSE_LOSS":
            # The archive contains just 361 minutes on Oct 9. Without a broker
            # daily candle this setup must be suppressed, even with valid quotes.
            assert not signals and not positions
            assert any(d.code == "PREV_SESSION_UNAVAILABLE" and d.strategy_name == name
                       for d in run(_rows(rc, NoTradeDecision)))
            return
        assert len(signals) == 1 and signals[0].strategy_name == name
        (pos,) = positions
        assert pos.option_type == "PE" and pos.entry_fill_source == "ASK"
        now = rc.clock.now_ist()
        minutes = (15 - now.hour) * 60 + 15 - now.minute
        closed = replay_minutes(rc, pos, minutes)
        assert not closed.is_open and closed.exit_reason == "EOD"
        assert closed.exit_fill_source == "BID" and closed.net_pnl is not None
