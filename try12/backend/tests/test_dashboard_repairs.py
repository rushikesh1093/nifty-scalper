import asyncio
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.api import dashboard_stream
from app.api.routes import market, trading
from app.services.trading.option_selector import option_selector
from tests.test_analytics_api import _get, _call


async def test_idle_stream_stops_on_disconnect(monkeypatch):
    client = MagicMock()
    client.__aenter__.return_value = client
    sub = client.pubsub.return_value
    sub.__aenter__.return_value = sub
    sub.subscribe = AsyncMock()
    started = asyncio.Event()
    async def idle():
        started.set()
        await asyncio.Event().wait()
        yield {}
    sub.listen = idle
    monkeypatch.setattr(dashboard_stream.aioredis, "from_url", lambda *a, **kw: client)
    async def disconnect():
        await started.wait()
        return {"type": "websocket.disconnect"}
    ws = MagicMock()
    ws.receive = disconnect
    await asyncio.wait_for(dashboard_stream.relay(ws, "feed:test", heartbeat=True), 2)
    sub.__aexit__.assert_awaited_once()
    client.__aexit__.assert_awaited_once()


async def test_optional_snapshot_preserves_missing_tick(monkeypatch):
    monkeypatch.setattr(market.redis_cache, "get_tick", AsyncMock(return_value=None))
    assert await market.get_tick("26000", optional=True) is None
    with pytest.raises(HTTPException) as error:
        await market.get_tick("26000")
    assert error.value.status_code == 404


async def test_partial_chart_history(monkeypatch):
    def bar(minute, close):
        return dict(timestamp=f"2026-12-18T09:{minute}:00+05:30", token="26000",
                    interval="ONE_MINUTE", open=10, high=12, low=8, close=close)
    monkeypatch.setattr(market.redis_cache, "get_candles", AsyncMock(return_value=[bar(16, 12)]))
    monkeypatch.setattr(market, "_load_db_candles", AsyncMock(return_value=[bar(15, 10), bar(16, 11)]))
    rows = await market.get_candles("26000", "ONE_MINUTE", 2, None)
    assert [r.close for r in rows] == [10, 12]


def test_dashboard_bad_dates(runtime_ctx):
    assert _get("/api/v1/market/option-chain/NIFTY", expiry="oops").status_code == 422
    assert _get("/api/v1/trading/market-study/intraday", date="oops").status_code == 422
    assert _call("POST", "/api/v1/trading/option-selector", json=dict(
        direction="BUY", underlying="NIFTY", spot_price=0)).status_code == 422


async def test_preview_forwards_expiry(runtime_ctx, monkeypatch):
    result = MagicMock(ranked=[], rejections={})
    select = AsyncMock(return_value=result)
    monkeypatch.setattr(option_selector, "_select", select)
    request = trading.OptionSelectorRequest(direction="BUY", underlying="NIFTY",
                                             spot_price=25000, expiry="2026-12-22")
    with pytest.raises(HTTPException) as error:
        await trading.select_option(request, None)
    assert error.value.status_code == 404
    assert select.await_args.kwargs["expiry"] == date(2026, 12, 22)
