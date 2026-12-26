"""Offline health checks use a disposable checkpoint and mocked Redis only."""
import json
from unittest.mock import AsyncMock

import pytest

from app.services.broker import history_store as hs
from app.services.broker import angel_client as ac


@pytest.fixture
def coordinator(tmp_path, monkeypatch):
    monkeypatch.setattr(hs, "CHECKPOINT_DB", tmp_path / "checkpoint.sqlite3")
    redis = AsyncMock()
    redis.time.return_value = (100, 0)
    redis.get.return_value = None
    return redis, hs.HistoryStore(lambda: redis)


async def provision(redis, store, **fields):
    await store.enroll(hs.history_key("demo"), verified_idle=True)
    key, raw = redis.set.await_args.args
    changed = json.dumps({**json.loads(raw), **fields})
    assert hs._checkpoint(key, raw, changed)
    redis.get.return_value = changed.encode()
    redis.reset_mock()
    return changed


async def test_missing_state_never_bootstraps(coordinator):
    redis, store = coordinator
    assert await store.health("") == "identity_missing"
    assert await store.health("demo") == "recovery_required"
    redis.get.return_value = "{}"
    assert await store.health("demo") == "recovery_required"
    assert not hs.CHECKPOINT_DB.exists()
    redis.set.assert_not_awaited()


@pytest.mark.parametrize("fields,expected", [
    ({}, "ok"), ({"until": 101}, "cooldown"), ({"until": 100}, "ok"),
    ({"feeds": {"a": 101}}, "paused"), ({"feeds": {"a": 99}}, "ok"),
    ({"dispatched": True, "busy": 99}, "recovery_required"),
    ({"dispatched": True, "busy": 102}, "ok"),
])
async def test_snapshot_is_read_only(coordinator, fields, expected):
    redis, store = coordinator
    await provision(redis, store, **fields)
    before = hs.CHECKPOINT_DB.read_bytes()
    assert await store.health(" DEMO ") == expected
    assert hs.CHECKPOINT_DB.read_bytes() == before
    redis.set.assert_not_awaited()


async def test_lost_stale_and_racing_state(coordinator):
    redis, store = coordinator
    good = await provision(redis, store)
    redis.get.return_value = "{}"
    assert await store.health("demo") == "recovery_required"
    redis.get.side_effect = [good, None, None]
    assert await store.health("demo") == "recovery_required"
    redis.get.side_effect = ["{}", good, good]
    assert await store.health("demo") == "ok"
    redis.get.side_effect = TimeoutError()
    assert await store.health("demo") == "unavailable"


async def test_health_distinguishes_active_fault_from_old_counters(coordinator, monkeypatch):
    from app import main
    redis, store = coordinator
    budget = ac.HistoryBudget(store=store)
    monkeypatch.setattr(ac, "history_budget", budget)
    monkeypatch.setattr(main.settings, "ANGEL_CLIENT_ID", "demo")
    monkeypatch.setattr(main.redis_cache, "health", AsyncMock(return_value=True))
    monkeypatch.setattr(main.market_manager, "recovery", {})
    bad = await main.health()
    assert bad["history_status"] == "degraded"
    assert bad["history_budget"]["state"] == "recovery_required"
    budget.counts["recovery_required"] = 173
    await provision(redis, store)
    good = await main.health()
    assert good["history_budget"]["counts"]["recovery_required"] == 173
    assert good["history_status"] == "ok"
    assert good["entry_block"] == bad["entry_block"]
    main.market_manager.recovery["test"] = {"pending_tail": True}
    assert (await main.health())["history_status"] == "degraded"
    monkeypatch.setattr(main.redis_cache, "health", AsyncMock(return_value=False))
    assert (await main.health())["history_budget"]["state"] == "unavailable"


def test_weekend_charts_require_agreeing_complete_spot_sessions(monkeypatch):
    from datetime import datetime, timedelta
    from app.services.market_data import market_manager as mm

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 26, 11, tzinfo=mm.IST)

    monkeypatch.setattr(mm, "datetime", Clock)
    start = datetime(2026, 12, 24, 9, 15, tzinfo=mm.IST)
    rows = [dict(timestamp=(start + timedelta(minutes=i)).isoformat(),
                 open=10, low=9, high=11, close=10) for i in range(375)]
    last = mm._complete_close(rows)
    assert last == start + timedelta(minutes=374)
    assert mm._complete_close(rows[1:]) is None
    assert mm._complete_close(rows + [dict(rows[0], timestamp=start + timedelta(days=1))]) is None
    both = {"NIFTY": last, "BANKNIFTY": last}
    assert mm._chart_end(Clock.now(), both) == last
    assert mm._chart_end(Clock.now(), {"NIFTY": last}) == last + timedelta(days=1)
    assert mm._chart_end(Clock.now(), dict(both, NIFTY=last - timedelta(days=1))) == last + timedelta(days=1)
    monday = datetime(2026, 12, 28, 9, 16, tzinfo=mm.IST)
    assert mm._chart_end(monday, both) == monday - timedelta(minutes=1)


async def test_seed_failure_visible_without_blocking_entries(coordinator, monkeypatch):
    from app import main
    from app.services.market_data import market_manager as mm
    redis, store = coordinator
    await provision(redis, store)
    monkeypatch.setattr(main.settings, "ANGEL_CLIENT_ID", "demo")
    monkeypatch.setattr(main.redis_cache, "health", AsyncMock(return_value=True))
    monkeypatch.setattr(ac, "history_budget", ac.HistoryBudget(store=store))
    manager = main.market_manager
    monkeypatch.setattr(manager, "recovery", {})
    monkeypatch.setattr(manager, "chart_seed", {"pending": 2})
    pending = await main.health()
    assert pending["history_status"] == "loading"
    seed = AsyncMock(side_effect=[RuntimeError("No candles"), None])
    monkeypatch.setattr(manager, "_seed_one_token", seed)
    monkeypatch.setattr(mm, "history_budget", ac.history_budget)
    await manager._seed_option_history([("1", "A"), ("2", "B")])
    actual = await main.health()
    assert actual["history_status"] == "degraded"
    assert actual["entry_block"] == pending["entry_block"]
    assert actual["chart_seed"]["failed"] == actual["chart_seed"]["loaded"] == 1
    assert actual["chart_seed"]["pending"] == 0
