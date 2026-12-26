"""Offline checks for the December delivery incidents."""
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.services.market_data import clock_health, feed, feed_guard, market_manager as mm
from tests.test_delivery_quality import clock_report
from tests.test_feed_recovery import BASE, TOKEN, bar, broker, prepare, repair, tick
from tests.test_ohlc_gap_fill import ohlc_db


def test_anchor_future_burst_survives_option_traffic(monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: elapsed)
    monkeypatch.setattr(clock_health, "time", clock)
    elapsed = 10
    health = clock_health.ClockHealth()
    health.track([(TOKEN, "NIFTY", "NSE")])
    option = tick()
    option.token = "1234"
    for _ in range(2000):
        health.record(option)
    for _ in range(10):
        health.record(tick(-132))
    assert health.status()["degraded"]
    assert health.status()["streams_60s"][TOKEN]["future"] == 10
    elapsed += 60
    assert not health.status()["degraded"]


def test_clock_step_and_hex_error(monkeypatch):
    report = clock_report().replace("Last Sync Error: 0", "Last Sync Error: 0x80070005")
    assert not clock_health.parse_status(report)["synced"]
    clock = SimpleNamespace(monotonic=lambda: elapsed, time=lambda: wall)
    monkeypatch.setattr(clock_health, "time", clock)
    health = clock_health.ClockHealth()
    elapsed, wall = 5, 1000
    health.probe()
    elapsed, wall = 35, 1029.868
    health.probe()
    assert health.status()["wall_step_ms"] == -132
    assert health.status()["degraded"]
    elapsed += 91
    assert not health.status()["degraded"]


def test_reconnect_requires_monotonic_ticks(monkeypatch):
    monkeypatch.setattr(feed_guard, "datetime", SimpleNamespace(now=lambda tz: BASE))
    guard = feed_guard.FeedGuard()
    guard.configure([(TOKEN, "NIFTY", "NSE")])
    guard.connected()
    assert guard.stale
    guard.observe(tick())
    assert not guard.stale
    guard.connected()
    guard.observe(tick(1))
    guard.observe(tick(-132))
    assert guard.stale and not guard.good
    assert guard.status()["rejected"] == {"future": 1, "exchange_regression": 1}
    guard.observe(tick())
    assert not guard.stale


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["send_subscribe", "send_unsubscribe"])
async def test_old_send_completion_cannot_edit_new_socket(monkeypatch, action):
    client = feed.MarketFeed()
    monkeypatch.setattr(feed, "_ws_is_open", lambda ws: True)
    async def change(payload):
        client._ws = object()
        client._sent_nfo = {"1"} if action == "send_unsubscribe" else set()
    client._ws = SimpleNamespace(send=change)
    await getattr(client, action)("NFO", ["1"])
    assert ("1" in client._sent_nfo) == (action == "send_unsubscribe")


@pytest.mark.asyncio
async def test_dynamic_batches_follow_latest_watchlist(monkeypatch):
    client = feed.MarketFeed()
    monkeypatch.setattr(feed, "_ws_is_open", lambda ws: True)
    messages = []
    async def send(payload):
        messages.append(json.loads(payload)["params"]["tokenList"][0]["tokens"])
        if len(messages) == 1:
            client.unsubscribe("NFO", ["55"])
    client._ws = SimpleNamespace(send=send)
    await client.send_subscribe("NFO", [str(i) for i in range(102)] + ["0"])
    assert list(map(len, messages)) == [50, 49, 2]
    assert "55" not in client.sent_nfo() and len(client.sent_nfo()) == 101
    await client.send_unsubscribe("NFO", client.sent_nfo())
    assert not client.sent_nfo() and list(map(len, messages[3:])) == [50, 50, 1]


@pytest.mark.asyncio
async def test_failed_close_aborts_only_stalled_transport(monkeypatch):
    client = feed.MarketFeed()
    client._running = True
    ws = client._ws = SimpleNamespace(close=AsyncMock(side_effect=TimeoutError), transport=Mock())
    monkeypatch.setattr(client.guard, "should_recycle", lambda: True)
    monkeypatch.setattr(feed, "history_budget", SimpleNamespace(paused=False))
    monkeypatch.setattr("app.core.alerts.alert", Mock())
    await client._watch_delivery(ws)
    ws.transport.abort.assert_called_once()


@pytest.mark.parametrize("duplicate", [True, False])
def test_cache_conflict_blocks_repair_before_request(ohlc_db, monkeypatch, duplicate):
    live, get = prepare(monkeypatch, [])
    if duplicate:
        live.append(bar(0))
    else:
        live[0] = bar(0, 222)
    with pytest.raises(RuntimeError, match="Duplicate|conflict"):
        repair()
    get.assert_not_awaited()


def test_merge_readback_verifies_contents(ohlc_db, monkeypatch):
    live, get = prepare(monkeypatch, [broker(i) for i in range(1, 18)])
    async def corrupt(token, rows):
        live.extend(rows)
        live[-1] = dict(rows[-1], close=101)
    monkeypatch.setattr(mm.redis_cache, "merge_history", corrupt)
    with pytest.raises(RuntimeError, match="conflict"):
        repair()
    get.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_live_insert_must_be_reconciled(monkeypatch):
    existing = {BASE: bar(0), BASE + timedelta(minutes=2): bar(2)}
    middle = BASE + timedelta(minutes=1)
    after = {**existing, middle: bar(1, 222)}
    monkeypatch.setattr(mm, "_read_session_rows", AsyncMock(side_effect=[existing, after]))
    monkeypatch.setattr(mm, "fill_ohlc_gaps", AsyncMock(return_value=1))
    monkeypatch.setattr(mm.angel_client, "get_candle_data", AsyncMock(return_value=[broker(1)]))
    monkeypatch.setattr(mm.redis_cache, "get_candles", AsyncMock(return_value=list(existing.values())))
    merge = AsyncMock()
    monkeypatch.setattr(mm.redis_cache, "merge_history", merge)
    audit = set()
    with pytest.raises(RuntimeError, match="Concurrent candle conflict"):
        await mm.recover_session_minutes(TOKEN, "NIFTY", BASE + timedelta(minutes=5), audit=audit)
    assert middle in audit
    merge.assert_not_awaited()


@pytest.mark.asyncio
async def test_unanchored_tail_is_visible_without_fabricating_bars(monkeypatch):
    monkeypatch.setattr(mm, "_read_session_rows", AsyncMock(return_value={BASE: bar(0)}))
    monkeypatch.setattr(mm.redis_cache, "get_candles", AsyncMock(return_value=[bar(0)]))
    get = AsyncMock()
    monkeypatch.setattr(mm.angel_client, "get_candle_data", get)
    status = {}
    await mm.recover_session_minutes(TOKEN, "NIFTY", BASE + timedelta(minutes=6), status=status)
    assert status["pending_tail"] == 4 and status["missing"] == 0
    get.assert_not_awaited()
