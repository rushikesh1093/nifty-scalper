"""Never start a service or use the live feed for these checks."""
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest

from app import main
from app.runtime.context import using
from app.services.market_data.entry_health import entry_block, primary_entry_block
from app.services.trading.paper_engine import paper_engine
from scripts import forward_trial as trial
from tests.helpers import fake_candidate, make_signal, run, stub_select
from tests.test_risk_gate import day, _positions, _decisions


def sample(**changes):
    state = dict(redis_ok=True, connected=True, session_valid=True, delivery={"stale": False},
                 publisher={"running": True, "degraded": False},
                 clock={"state": "observed", "degraded": False}, recovery={})
    return entry_block(**{**state, **changes})


@pytest.mark.parametrize("change,expected", [
    ({}, None), ({"redis_ok": False}, "redis_unavailable"),
    ({"connected": False}, "feed_disconnected"),
    ({"session_valid": False}, "session_invalid"),
    ({"delivery": {"stale": True}}, "delivery_stale"),
    ({"publisher": {"running": True, "degraded": True}}, "publisher_unavailable"),
    ({"clock": {"state": "pending", "degraded": False}}, "clock_unverified"),
    ({"clock": {"degraded": True}}, "clock_unverified"),
    ({"clock": {"degraded": True, "future_warning": True}}, "future_ticks"),
    ({"recovery": {"NIFTY": {"error": "HistoryDeferred", "missing": 1}}}, "candle_recovery"),
    ({"recovery": {"NIFTY": {"error": "HistoryDeferred", "missing": 0, "comparison_only": True}}}, None),
])
async def test_primary_and_trial_contract(monkeypatch, change, expected):
    probe = AsyncMock(return_value=sample(**change))
    monkeypatch.setattr(main, "primary_entry_block", probe)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app)) as client:
        assert await probe() == await trial.read_entry_block(client) == expected


@pytest.mark.parametrize("payload", [{}, {"allowed": True}, {"allowed": 1, "reason": None},
                                    {"allowed": True, "reason": "future_ticks"}, None])
async def test_malformed_response_cannot_authorize(payload):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json=payload if payload is not None else []))) as client:
        assert await trial.read_entry_block(client) == "health_unavailable"


def test_no_stale_polled_pass_or_denial(monkeypatch):
    values = iter([None, "future_ticks", None])
    def respond(request):
        reason = next(values)
        return httpx.Response(200, json={"allowed": reason is None, "reason": reason})
    factory = httpx.AsyncClient
    monkeypatch.setattr(trial.httpx, "AsyncClient",
                        lambda **kw: factory(transport=httpx.MockTransport(respond), **kw))
    assert [run(trial.trial_entry_block()) for _ in range(3)] == [None, "future_ticks", None]


@pytest.mark.parametrize("trial_worker", [False, True])
@pytest.mark.parametrize("when", ["before", "during", "timeout", "after"])
def test_paper_entry_and_exit(day, sqlite_db, monkeypatch, trial_worker, when):
    states = {"before": ["future_ticks"], "during": [None, "delivery_stale"],
              "timeout": [TimeoutError()], "after": [None, None, "future_ticks"]}
    probe = AsyncMock(side_effect=states[when])
    engine = trial.TrialEngine() if trial_worker else paper_engine
    stub_select(monkeypatch, fake_candidate(ltp=40, lot_size=65))
    with using(replace(day, entry_health=probe)):
        assert run(engine.handle_signal(make_signal())) is (when == "after")
        if when == "after":
            (position,) = _positions(sqlite_db)
            run(engine._close_position(position.id, 30, "SL"))
            assert not _positions(sqlite_db)[0].is_open
            assert probe.await_count == 2
        else:
            assert not _positions(sqlite_db)
            (decision,) = _decisions(sqlite_db)
            assert decision.code == "FEED_UNAVAILABLE"
            assert probe.await_count == (2 if when == "during" else 1)


async def test_primary_reads_fresh_stream_and_clock(monkeypatch):
    from app.services.market_data.feed import market_feed
    from app.services.market_data.market_manager import market_manager
    from app.services.broker.angel_client import _session
    from app.services.cache.redis_client import redis_cache
    monkeypatch.setattr(redis_cache, "health", AsyncMock(return_value=True))
    monkeypatch.setattr(type(market_feed), "is_connected", property(lambda _: True))
    monkeypatch.setattr(_session, "is_valid", lambda: True)
    monkeypatch.setattr(market_feed.guard, "status", lambda: {"stale": False})
    monkeypatch.setattr(market_manager, "recovery", {})
    monkeypatch.setattr(market_manager.publisher, "status", lambda: {"running": True, "degraded": False})
    monkeypatch.setattr(market_manager.clock, "status", lambda: {"degraded": True, "future_warning": True})
    assert await primary_entry_block() == "future_ticks"
    monkeypatch.setattr(market_manager.clock, "status", lambda: {"degraded": False, "state": "observed"})
    assert await primary_entry_block() is None


@pytest.mark.parametrize("trial_worker", [False, True])
def test_dec24_entry_window(day, sqlite_db, monkeypatch, trial_worker):
    # Synthetic arrivals reproduce the aggregate at 12:40:02.153685 IST.
    from types import SimpleNamespace
    from datetime import datetime
    from app.services.market_data.clock_health import ClockHealth
    from app.services.market_data import clock_health
    from app.services.trading.option_selector import option_selector
    from tests.helpers import allow_regime, pin_ist_time

    entry = datetime.fromisoformat("2026-12-24T12:40:02.153685+05:30")
    pin_ist_time(monkeypatch, entry.time())
    strategy = "AFTERNOON_CONTINUATION"
    allow_regime(monkeypatch, user_flags={strategy: True})
    monkeypatch.setattr(clock_health, "time", SimpleNamespace(monotonic=lambda: 100))
    monitor = ClockHealth()
    monitor.sample = {"state": "observed", "warning": False}
    for i in range(15045):
        monitor.record(SimpleNamespace(token="26000", received_at=entry,
                       exchange_ts=int(entry.timestamp() * 1000) + (100 if i < 4256 else -20)))
    assert monitor.status()["future_60s"] == 4256
    async def local():
        return sample(clock=monitor.status())
    monkeypatch.setattr(main, "primary_entry_block", local)
    factory = httpx.AsyncClient
    monkeypatch.setattr(trial.httpx, "AsyncClient", lambda **kw: factory(
        transport=httpx.ASGITransport(app=main.app), **kw))
    select = AsyncMock()
    monkeypatch.setattr(option_selector, "select", select)
    engine = trial.TrialEngine() if trial_worker else paper_engine
    with using(replace(day, entry_health=trial.trial_entry_block if trial_worker else local)):
        assert not run(engine.handle_signal(make_signal(strategy=strategy)))
        select.assert_not_awaited()
        assert not _positions(sqlite_db)
        (decision,) = _decisions(sqlite_db)
        assert decision.code == "FEED_UNAVAILABLE" and "future_ticks" in decision.reason
