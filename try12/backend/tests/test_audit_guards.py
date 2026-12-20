import asyncio
from datetime import datetime, timedelta, timezone

from app.services.market_data.feed import TickData
from app.services.market_data.tick_writer import CandleBuilder, TickWriter
from app.services.trading import fills, entry_clock

NOW = datetime(2026, 12, 16, 5, 0, tzinfo=timezone.utc)


def tick(seconds, price):
    return TickData("26000", "NSE", price, received_at=NOW + timedelta(seconds=seconds))


def test_clocks():
    for minutes in (0, 1, 2, 40):
        assert entry_clock.current(NOW - timedelta(minutes=minutes), NOW) == (minutes == 1)
    assert fills.tick_age_seconds({"ts": (NOW + timedelta(hours=1)).isoformat()}, NOW) is None
    assert fills.tick_age_seconds({"ts": NOW.isoformat(),
                                   "exchange_ts": (NOW.timestamp() - 300) * 1000}, NOW) == 300


def test_late_ticks():
    builder = CandleBuilder()
    for seconds, price in [(0, 100), (65, 102), (0, 80), (61, 90), (69, -1), (120, 104)]:
        bar = builder.update(tick(seconds, price))
    assert builder.rejected == 3
    assert bar["open"] == bar["low"] == bar["close"] == 102


def test_forward_exit_lattice():
    from dataclasses import replace
    from app.core.paper_budget import budget_params

    p = replace(budget_params(80000), forward_trio=True)
    assert fills.exit_fill(100, 104, 103, 104, 1, "SL", p)[0] <= 100
    assert fills.exit_fill(122.05, 123, 122, 123, 1, "TARGET", p)[0] == 121.9
    assert fills.exit_fill(100, 95, 96, 96.5, 1, "SL", p)[0] == 95


def test_shutdown_drain_and_retry():
    async def scenario():
        w = TickWriter()
        saved = []
        failed = asyncio.Event()

        async def sink(batch):
            if not failed.is_set():
                failed.set()
                raise OSError("transaction refused")
            saved.extend(batch)

        w._flush_buffer = sink
        await w.start()
        await w.push(tick(0, 100))
        await asyncio.wait_for(failed.wait(), 4)
        await w.push(tick(1, 101))
        await w.stop()
        assert [r.ltp for r in saved] == [100, 101]
        assert w.failures == 1 and not w._pending
    asyncio.run(scenario())


def test_quality_view(tmp_path):
    import sqlite3
    from app.research.quality import scan
    path = tmp_path / "quotes.db"
    db = sqlite3.connect(path)
    db.execute("create table opt_min(minute,expiry,ltp,bid,ask)")
    db.executemany("insert into opt_min values(?,?,?,?,?)", [
        ("2026-12-16T12:20", exp, 100, bid, 101)
        for exp, bid in [("2026-12-15", 99), ("2026-12-22", 102), ("2026-12-22", 99)]])
    db.commit()
    db.close()
    before = path.read_bytes()
    assert scan(path) == {"expired": 1, "crossed": 1, "eligible": 1}
    assert path.read_bytes() == before


def test_watchlist_rollover():
    from scripts.intelligence import coverage

    sent = {"sent_nfo": ["A", "B", "open"]}
    assert coverage(sent, {}) is None
    assert coverage(sent, {"expected": ["B", "C"], "tokens": ["A"]}) == {
        "expected": 2, "sent": 1, "fresh": 0, "missing": ["C"], "unpriced": ["B"]}
    assert "open" in sent["sent_nfo"]


def test_three_independent_cache_namespaces():
    from scripts.forward_trial import Market

    async def check():
        original = object()
        trial, shadow = Market(original), Market(original)
        await trial.set("pos:1", "trial")
        await shadow.set("pos:1", "shadow")
        await trial.delete("pos:1")
        assert await trial.get("pos:1") is None
        assert await shadow.get("pos:1") == "shadow"

    asyncio.run(check())


def test_restore_retries(runtime_ctx, sqlite_db, monkeypatch):
    from app.services.trading import strategy_runner as sr
    from tests.helpers import run
    runner = sr.StrategyRunner()
    with monkeypatch.context() as m:
        def unavailable():
            raise OSError("offline")
        m.setattr(sr, "sessions", unavailable)
        run(runner._restore_strategy_state())
        assert runner._restore_pending
    run(runner._restore_strategy_state())
    assert not runner._restore_pending


def test_commit_order(monkeypatch):
    from app.services.market_data import tick_writer as tw
    from unittest.mock import AsyncMock

    async def check():
        w = TickWriter()
        events = []
        session = AsyncMock()
        session.__aenter__.return_value = session

        async def commit():
            events.append("commit")

        async def publish(*args):
            events.append("redis")

        monkeypatch.setattr(tw, "AsyncSessionLocal", lambda: session)
        monkeypatch.setattr(tw.redis_cache, "push_candle", publish)
        session.commit.side_effect = commit
        await w._flush_buffer([tick(0, 100), tick(60, 101)])
        assert events == ["commit", "redis"]
        session.commit.side_effect = OSError("uncertain")
        import pytest
        with pytest.raises(OSError):
            await w._flush_buffer([tick(120, 102)])
        assert w.commit_uncertain and events == ["commit", "redis"]
        assert w._candle_builder._candles["26000"]["close"] == 101

    asyncio.run(check())


def test_exchange_order_and_depth():
    b = CandleBuilder()
    price = tick(60, 105)
    price.exchange_ts = int(NOW.timestamp() * 1000)
    b.update(price)
    assert b.rejected and not b._candles
    assert fills.quote_record({"best_bid_qty": 20}, 0, 65, "bid")["depth"] == "thin"


def test_atomic_snapshot(monkeypatch):
    from app.services.cache.redis_client import RedisCache
    from unittest.mock import AsyncMock, MagicMock
    cache = RedisCache()
    client, transaction = MagicMock(), MagicMock()
    client.pipeline.return_value.__aenter__.return_value = transaction
    transaction.execute = AsyncMock()
    monkeypatch.setattr(cache, "_r", lambda: client)
    asyncio.run(cache.set_snapshot("T", {"ltp": 100}))
    client.pipeline.assert_called_once_with(transaction=True)
    assert [c.args[0] for c in transaction.setex.call_args_list] == ["ltp:T", "tick:T"]
    transaction.execute.assert_awaited_once()


def test_health_matches_execution_clock():
    from app.services.market_data.data_health import quote_checks
    now = NOW
    quotes = {"future": {"ts": (now + timedelta(seconds=10)).isoformat()},
              "old": {"ts": now.isoformat(), "exchange_ts": (now.timestamp()-95)*1000},
              "bad": {"ts": now.isoformat(), "exchange_ts": "invalid"}}
    assert quote_checks(quotes, now, 60, 5)["stale"] == 3


def test_subscription_reconnect_and_failure():
    from app.services.market_data.feed import MarketFeed
    from tests.test_feed_status import _StateWS, State
    from unittest.mock import AsyncMock
    import pytest

    async def check():
        feed = MarketFeed()
        feed._ws = _StateWS(State.OPEN)
        feed.subscribe("NFO", [str(i) for i in range(84)])
        await feed._send_subscriptions()
        assert len(feed.sent_nfo()) == 84 and len(feed._ws.sent) == 2
        feed._ws.send = AsyncMock(side_effect=OSError("offline"))
        with pytest.raises(OSError):
            await feed._send_subscriptions()
        assert not feed.sent_nfo()
        feed._ws = _StateWS(State.OPEN)
        await feed._send_subscriptions()
        assert len(feed.sent_nfo()) == 84
    asyncio.run(check())


def test_late_quote_never_replaces_cached_price(monkeypatch):
    from app.services.market_data import market_manager as mm
    from unittest.mock import AsyncMock
    manager = mm.MarketManager()
    cache, writer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(mm, "redis_cache", cache)
    monkeypatch.setattr(mm, "tick_writer", writer)

    async def check():
        await manager._on_tick(tick(65, 100))
        await manager._on_tick(tick(60, 90))
        assert cache.set_snapshot.await_count == 1
        assert cache.publish_tick.await_count == 1
        cache.set_snapshot.side_effect = OSError("offline")
        await manager._on_tick(tick(66, 101))
        assert manager.cache_failures == manager.cache_rejections == 1
        assert writer.push.await_count == 3
    asyncio.run(check())
