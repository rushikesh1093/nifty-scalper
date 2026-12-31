"""Offline reproductions of socket backlog, clock skew and missing spot bars."""
import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.market_data import feed_guard as fg
from app.services.market_data import market_manager as mm
from app.services.market_data.feed import MarketFeed, TickData
from app.services.market_data.tick_publisher import TickPublisher
from tests.test_ohlc_gap_fill import ohlc_db

BASE = datetime(2026, 12, 23, 9, 15, tzinfo=mm.IST)
TOKEN = "26000"


def tick(lag=0):
    return TickData(TOKEN, "NSE", 24000, received_at=BASE,
                    exchange_ts=int(BASE.timestamp() * 1000) - lag)


def test_slow_cache_never_blocks_raw_or_reorders_quotes(monkeypatch):
    async def check():
        gate = asyncio.Event()
        sent = []

        async def publish(batch):
            await gate.wait()
            sent.extend(x["ltp"] for x in batch)

        manager = mm.MarketManager()
        monkeypatch.setattr(mm.redis_cache, "publish_batch", publish)
        push = AsyncMock()
        monkeypatch.setattr(mm.tick_writer, "push", push)
        manager.publisher.start()
        try:
            for i in range(300):
                item = tick()
                item.ltp += i
                await manager._on_tick(item)
            await manager._on_tick(tick(-132))
            await manager._on_tick(tick(1000))
            assert manager.future_quotes == 1 and manager.cache_rejections == 2
            assert push.await_count == 302 and not sent
            gate.set()
            await manager.publisher.queue.join()
            assert sent == list(range(24000, 24300))
            assert manager.publisher.batches == 3
        finally:
            await manager.publisher.stop()
        assert not manager.publisher.status()["running"]
    asyncio.run(asyncio.wait_for(check(), 4))


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [False, True])
async def test_recovery_burst_2307(monkeypatch, blocked):
    """A buffered socket can return an entire burst without yielding to Redis."""
    manager = mm.MarketManager()
    gate = asyncio.Event()
    raw, sent = [], []

    async def push(item):
        raw.append(item.ltp)

    async def publish(batch):
        if blocked:
            await gate.wait()
        sent.extend(row["ltp"] for row in batch)

    monkeypatch.setattr(mm.tick_writer, "push", push)
    monkeypatch.setattr(mm.redis_cache, "publish_batch", publish)
    pub = manager.publisher
    pub.start()
    expected = list(range(24000, 24000 + 2307))
    try:
        for price in expected:
            item = tick()
            item.ltp = price
            await manager._on_tick(item)
        assert raw == expected
        assert pub.overflow == 0
        if blocked:
            assert not sent
        else:
            # Extra queue space alone would still starve the publisher.
            assert sent and pub.peak_pending < len(expected) // 2
    finally:
        gate.set()
        await pub.stop()
    assert sent == expected
    assert pub.expired == pub.skipped == pub.failed == 0
    assert pub.queue.empty()


def test_bounded_queue_failure_and_recovery():
    async def check():
        send = AsyncMock(side_effect=[OSError(), None])
        pub = TickPublisher(SimpleNamespace(publish_batch=send), capacity=2)
        for i in range(3):
            pub.submit(i)
        pub.start()
        await pub.queue.join()
        assert pub.failed == 2 and pub.skipped == 1 and pub.degraded
        pub.submit(4)
        await pub.stop()
        assert pub.batches == 1 and send.await_args.args == ([4],) and not pub.degraded
    asyncio.run(check())


def test_snapshot_keys_and_pubsub_stay_in_one_transaction(monkeypatch):
    pipe = MagicMock()
    pipe.execute = AsyncMock()
    r = MagicMock()
    r.pipeline.return_value.__aenter__.return_value = pipe
    monkeypatch.setattr(mm.redis_cache, "_r", lambda: r)
    rows = [dict(token=TOKEN, ltp=i) for i in [111, 112]]
    asyncio.run(mm.redis_cache.publish_batch(rows))
    r.pipeline.assert_called_once_with(transaction=True)
    pipe.execute.assert_awaited_once()
    assert [c.args[0] for c in pipe.setex.call_args_list] == ["ltp:26000", "tick:26000"] * 2
    assert [json.loads(c.args[1]) for c in pipe.publish.call_args_list] == rows


def test_stalled_socket_cooldown_and_session_boundaries(monkeypatch):
    clock = SimpleNamespace(now=lambda tz: local, monotonic=lambda: elapsed)
    monkeypatch.setattr(fg, "datetime", clock)
    monkeypatch.setattr(fg, "time", clock)
    local, elapsed = BASE, 0
    guard = fg.FeedGuard()
    assert not guard.should_recycle()
    elapsed = 40
    assert not guard.should_recycle()  # no confirmed session
    guard.observe(tick(1))
    guard.observe(tick(135000))
    elapsed = 52
    assert not guard.should_recycle() and guard.stale
    guard.observe(tick(2))
    assert not guard.stale
    elapsed = 73
    assert guard.should_recycle()
    guard.reset()
    guard.observe(tick())
    elapsed += 21
    assert not guard.should_recycle()
    elapsed += 120
    assert guard.should_recycle()
    guard.reset()
    guard.observe(tick())
    elapsed += 150
    local = BASE.replace(hour=15, minute=30)
    assert not guard.should_recycle() and not guard.stale


def test_stop_does_not_leave_reconnect_or_duplicate_handlers(monkeypatch):
    async def check():
        feed = MarketFeed()
        handler = AsyncMock()
        feed.add_async_handler(handler)
        feed.add_async_handler(handler)
        assert len(feed._async_handlers) == 1
        monkeypatch.setattr(feed, "_connect_loop", asyncio.Event().wait)
        await feed.start()
        task = feed._connect_task
        await feed.start()
        assert feed._connect_task is task
        await feed.stop()
        assert task.done()
    asyncio.run(check())


def bar(i, price=111):
    return dict(token=TOKEN, symbol="NIFTY", interval="ONE_MINUTE",
                timestamp=(BASE + timedelta(minutes=i)).isoformat(),
                open=price, high=price, low=price, close=price, volume=0)


def broker(i):
    return [bar(i)["timestamp"], 101, 103, 99, 100, 0]


def prepare(monkeypatch, response):
    live = [bar(0), bar(18)]
    assert asyncio.run(mm.fill_ohlc_gaps(live, "NSE")) == 2
    get = AsyncMock(return_value=response)
    monkeypatch.setattr(mm.angel_client, "get_candle_data", get)
    monkeypatch.setattr(mm.redis_cache, "get_candles", AsyncMock(return_value=live))

    async def merge(token, rows):
        live.extend(rows)
    monkeypatch.setattr(mm.redis_cache, "merge_history", merge)
    return live, get


def repair():
    return asyncio.run(mm.recover_session_minutes(TOKEN, "NIFTY", BASE + timedelta(minutes=25)))


def test_seventeen_missing_live_minutes_repaired_once(ohlc_db, monkeypatch):
    live, get = prepare(monkeypatch, [broker(i) for i in range(19)])
    assert repair() == 17 and repair() == 0
    get.assert_awaited_once()
    assert get.await_args.kwargs["symbol_token"] == "99926000"
    assert len(live) == 19 and live[0]["close"] == 111
    assert live[1]["close"] == 111 and live[2]["close"] == 100
    live.pop()
    assert repair() == 1 and len(live) == 19
    get.assert_awaited_once()


@pytest.mark.parametrize("bad", [[], [broker(1)], [broker(17), broker(17)],
                                [[bar(17)["timestamp"], 1, 1, 2, 3, 0]],
                                [[bar(17)["timestamp"], 1, float("inf"), 1, 1, 0]],
                                [["2026-12-23T09:32:00", 1, 1, 1, 1, 0]]])
def test_invalid_or_partial_history_never_written(ohlc_db, monkeypatch, bad):
    live, _ = prepare(monkeypatch, [broker(i) for i in range(1, 17)] + bad)
    with pytest.raises(ValueError):
        repair()
    rows = asyncio.run(mm._read_session_rows(TOKEN, BASE, BASE + timedelta(minutes=30)))
    assert len(rows) == len(live) == 2


def test_volume_from_missing_minutes_never_becomes_one_bar():
    from app.services.market_data.tick_writer import CandleBuilder
    builder = CandleBuilder()
    for seconds, volume in [(0, 100), (1080, 9000), (1100, 9030), (1140, 9060)]:
        done = builder.update(TickData("1", "NFO", 100, volume=volume,
                                      received_at=BASE + timedelta(seconds=seconds)))
    assert done["volume"] == 30


def test_future_lot_size_and_contract_token(ohlc_db, monkeypatch):
    name = "NIFTY29DEC26FUT"
    token = "58875"
    live = [dict(bar(i), token=token, symbol=name) for i in [0, 2]]
    assert asyncio.run(mm.fill_ohlc_gaps(live, "NFO")) == 2
    get = AsyncMock(return_value=[broker(1)[:-1] + [2]])
    monkeypatch.setattr(mm.angel_client, "get_candle_data", get)
    monkeypatch.setattr(mm.redis_cache, "get_candles", AsyncMock(return_value=live))

    async def merge(key, rows):
        live.extend(rows)

    monkeypatch.setattr(mm.redis_cache, "merge_history", merge)
    now = BASE + timedelta(minutes=5)
    with pytest.raises(ValueError):
        asyncio.run(mm.recover_session_minutes(token, name, now, exchange="NFO", lot_size=None))
    assert asyncio.run(mm.recover_session_minutes(token, name, now, exchange="NFO", lot_size=65)) == 1
    assert live[-1]["volume"] == 130 and get.await_args.kwargs["symbol_token"] == token


def test_watchdog_reopens_and_resubscribes_without_login(monkeypatch):
    from app.services.market_data import feed as mod

    async def check():
        feed = MarketFeed()
        feed.subscribe("NFO", ["1", "2"])
        feed.subscribe("NSE", [TOKEN])
        feed._running = True
        login = AsyncMock()
        monkeypatch.setattr(mod.angel_client, "ensure_logged_in", AsyncMock())
        monkeypatch.setattr(mod.angel_client, "login", login)
        sockets = []

        class Socket:
            def __init__(self):
                self.closed = asyncio.Event()
                self.sent = []
                sockets.append(self)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def send(self, payload):
                self.sent.append(json.loads(payload))
                if len(sockets) == 2:
                    feed._running = False
                    self.closed.set()

            async def close(self, code, reason):
                assert code == 1012
                self.closed.set()

            def __aiter__(self):
                return self

            async def __anext__(self):
                await self.closed.wait()
                raise StopAsyncIteration

        def stall():
            feed.guard.recycling = True
            return True

        monkeypatch.setattr(feed.guard, "should_recycle", stall)
        monkeypatch.setattr(mod.websockets, "connect", lambda *a, **kw: Socket())
        await asyncio.wait_for(feed._connect_loop(), 5)
        assert len(sockets) == 2 and feed._ws is None and feed._hb_task.done()
        assert sockets[0].sent[0]["params"] == sockets[1].sent[0]["params"]
        assert feed._sent_nfo == {"1", "2"}
        login.assert_not_awaited()

    asyncio.run(check())


def test_unconfirmed_insert_never_published(ohlc_db, monkeypatch):
    live, _ = prepare(monkeypatch, [broker(i) for i in range(1, 18)])
    monkeypatch.setattr(mm, "fill_ohlc_gaps", AsyncMock(return_value=17))
    with pytest.raises(RuntimeError, match="readback"):
        repair()
    assert len(live) == 2


def test_late_cache_retry_does_not_refetch_or_reinsert(ohlc_db, monkeypatch):
    live, get = prepare(monkeypatch, [broker(i) for i in range(1, 18)])
    merge = mm.redis_cache.merge_history
    monkeypatch.setattr(mm.redis_cache, "merge_history", AsyncMock(side_effect=TimeoutError))
    with pytest.raises(TimeoutError):
        repair()
    assert len(live) == 2
    monkeypatch.setattr(mm.redis_cache, "merge_history", merge)
    assert repair() == 17 and len(live) == 19
    get.assert_awaited_once()


def test_no_fill_beyond_last_live_anchor_or_on_changed_gap(ohlc_db, monkeypatch):
    live, get = prepare(monkeypatch, [])
    with pytest.raises(ValueError, match="gaps changed"):
        asyncio.run(mm.recover_session_minutes(TOKEN, "NIFTY", BASE + timedelta(minutes=25),
                                               expected=set()))
    get.assert_not_awaited()
    assert len(live) == 2
