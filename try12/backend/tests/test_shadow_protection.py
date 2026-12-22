"""Exercise the shadow-only exit through isolated paper ledgers and synthetic ticks."""
from datetime import time

import pytest
from sqlalchemy import select

from app.db.models.risk import PositionEvent
from app.services.trading.exit_plan import ExitPlan
from app.services.trading.paper_engine import PaperEngine
from scripts.forward_trial import TrialEngine
from scripts.momentum_shadow import MOM, PM, TRAIL_LABEL, ShadowEngine, audit
from tests.helpers import add_position, get_position, run, seed_config


@pytest.fixture
def book(runtime_ctx, sqlite_db, fake_redis):
    run(seed_config(sqlite_db))

    def enter(strategy=PM, retry=True, **overrides):
        fields = dict(
            strategy_name=strategy, entry_indicators={"trial_retry": retry},
            actual_entry=109.25, entry_price=109.25, initial_stop_loss=92.85,
            stop_loss=92.85, target=152.95, initial_risk=16.40, r_source="ENTRY",
            entry_time=runtime_ctx.clock.now_utc(), trade_amount_used=7101.25,
            option_type="PE", exit_plan=ExitPlan(
                strategy=strategy, side="SELL", spot_entry=25322.1, spot_stop=25383.2,
            ).to_dict(),
        )
        fields.update(overrides)
        return run(add_position(sqlite_db, **fields))

    def tick(engine, pid, price, age=0, spot=25300, at=time(13), invalid=False, depth=65):
        runtime_ctx.clock.advance(seconds=1)
        fake_redis.put_tick("26000", spot)
        fake_redis.put_tick("OPT1", price, bid=0 if invalid else price-.10,
                            ask=price+.10, age_s=age)
        fake_redis.kv["tick:OPT1"]["best_bid_qty"] = depth
        pos = run(get_position(sqlite_db, pid))
        run(engine._check_position(pos, at, time(15, 15)))
        return run(get_position(sqlite_db, pid))

    async def events(pid):
        async with sqlite_db() as db:
            return (await db.scalars(select(PositionEvent).where(
                PositionEvent.position_id == pid, PositionEvent.tier_label == TRAIL_LABEL
            ).order_by(PositionEvent.id))).all()

    return enter, tick, lambda pid: run(events(pid))


def test_2r_threshold_persistence_reversal_and_accounting(book, sqlite_db):
    enter, tick, events = book
    pid = enter()
    engine = ShadowEngine()
    assert tick(engine, pid, 142.00).trailing_sl is None
    assert tick(engine, pid, 142.05).trailing_sl == 125.65
    assert tick(engine, pid, 142.05).trailing_sl == 125.65
    assert tick(engine, pid, 140).trailing_sl == 125.65
    assert tick(engine, pid, 150.25).trailing_sl == 133.85
    engine = ShadowEngine()
    saved = tick(engine, pid, 135)
    assert saved.is_open and saved.initial_stop_loss == 92.85
    assert saved.stop_loss == saved.trailing_sl == 133.85
    assert saved.exit_plan["spot_stop"] == 25383.2

    async def status():
        async with sqlite_db() as db:
            return (await audit(db))["afternoon_retry_trail"]["open"]

    assert run(status())[0]["armed"]
    closed = tick(engine, pid, 133.85)
    assert not closed.is_open and closed.exit_reason == "SL"
    assert closed.exit_fill_source == "BID" and closed.actual_exit <= 133.75
    assert closed.brokerage == 40 and closed.statutory_charges > 0
    assert closed.net_pnl == round(closed.gross_pnl - 40 - closed.statutory_charges, 2)
    assert not run(status())
    assert [(e.from_value, e.to_value) for e in events(pid)] == [(92.85,125.65),(125.65,133.85)]


@pytest.mark.parametrize("engine,strategy,retry", [
    (PaperEngine, PM, True), (TrialEngine, PM, True), (ShadowEngine, PM, False),
    (ShadowEngine, PM, None), (ShadowEngine, PM, "true"),
    (ShadowEngine, MOM, True), (ShadowEngine, "EMA_RSI_PULLBACK_15M", True),
])
def test_no_shadow_trail_outside_scope(book, engine, strategy, retry):
    enter, tick, events = book
    pid = enter(strategy, retry)
    pos = tick(engine(), pid, 150.25)
    assert pos.is_open and not events(pid)
    if strategy == PM:
        assert pos.stop_loss == 92.85 and pos.trailing_sl is None


@pytest.mark.parametrize("kwargs", [{"age": 90}, {"age": -1}, {"invalid": True}, {"depth": 64}, {"depth": None}])
def test_bad_tick_never_arms(book, kwargs):
    enter, tick, events = book
    pid = enter()
    assert tick(ShadowEngine(), pid, 150.25, **kwargs).trailing_sl is None
    assert not events(pid)


@pytest.mark.parametrize("kwargs,reason", [({"spot": 25390}, "SPOT_SL"), ({"at": time(15,15)}, "EOD")])
def test_existing_exit_has_priority(book, kwargs, reason):
    enter, tick, events = book
    pid = enter()
    closed = tick(ShadowEngine(), pid, 150.25, **kwargs)
    assert not closed.is_open and closed.exit_reason == reason
    assert not events(pid)


def test_gap_does_not_fill_at_trail(book):
    enter, tick, _ = book
    pid = enter()
    tick(ShadowEngine(), pid, 150.25)
    closed = tick(ShadowEngine(), pid, 98, depth=0)
    assert not closed.is_open and closed.actual_exit <= 98
