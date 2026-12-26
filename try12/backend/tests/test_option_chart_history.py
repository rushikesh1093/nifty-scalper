"""Isolated tests for startup option history only."""
import json
import pytest
from unittest.mock import MagicMock, AsyncMock

from redis.exceptions import WatchError

from app.services.cache.redis_client import redis_cache
from tests.test_live_hardening import _client_with, _Resp


async def test_chart_cooldown_and_explicit_retry_after(monkeypatch):
    limited = _Resp(429)
    limited.headers = {"Retry-After": "90"}
    ac, calls, sleeps = _client_with(monkeypatch, [
        limited, _Resp(403, "exceeding access rate"), _Resp(200), _Resp(200)])
    client = ac.AngelClient()
    for delay in (90, 125):
        with pytest.raises(ac.HistoryDeferred):
            await client.get_candle_data("NFO", "1", "ONE_MINUTE", "a", "b", option_chart=True)
        assert ac.history_budget.status()["cooldown_s"] == delay
        with pytest.raises(ac.HistoryDeferred):
            await client.get_candle_data("NSE", "99926000", "ONE_MINUTE", "a", "b")
        sleeps.append(delay)
    for token in ("1", "2"):
        await client.get_candle_data("NFO", token, "ONE_MINUTE", "a", "b", option_chart=True)
    assert [c["symboltoken"] for c in calls] == ["1", "1", "1", "2"]
    waits = [s for s in sleeps if s > 1]
    assert len(waits) == 3
    for actual, expected in zip(waits, (90, 125, 10)):
        assert abs(expected - actual) < .1


async def test_option_cooldown_does_not_block_index(monkeypatch):
    ac, _, sleeps = _client_with(monkeypatch, [_Resp(200)])
    ac.history_budget.background.append(0)
    await ac.AngelClient().get_candle_data("NSE", "99926000", "ONE_MINUTE", "a", "b")
    assert all(s < 1 for s in sleeps)


async def test_merge_retries_and_preserves_live_candles(monkeypatch):
    def row(minute, price):
        return {"timestamp": f"2026-12-18T09:{minute}:00+05:30", "close": price}
    client = MagicMock()
    p = client.pipeline.return_value
    p.__aenter__.return_value = p
    p.watch = AsyncMock()
    p.lrange = AsyncMock(side_effect=[[], [json.dumps(row(16, 100)), json.dumps(row(17, 110))]])
    p.execute = AsyncMock(side_effect=[WatchError(), None])
    monkeypatch.setattr(redis_cache, "_redis", client)
    await redis_cache.merge_option_history("123", [row(15, 80), row(16, 90)])
    key, *bars = p.rpush.call_args.args
    assert key == "ohlc:123:ONE_MINUTE"
    assert [json.loads(b)["close"] for b in bars] == [80, 100, 110]
    assert p.watch.await_count == 2
