"""Offline regression cases for the moving option universe and feed diagnostics."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import app.services.market_data.market_manager as mm
from scripts import observer

NOW = datetime(2026, 12, 21, 9, 20, tzinfo=timezone(timedelta(hours=5, minutes=30)))


def test_recenter_retry_and_expiry(monkeypatch):
    manager = mm.MarketManager()
    sent = {"future"}
    prices = {mm.settings.NIFTY_TOKEN: 25000, mm.settings.BANKNIFTY_TOKEN: 55000}
    batches = []

    @asynccontextmanager
    async def session():
        yield None

    async def expiries(db, name, as_of):
        return [as_of, as_of + timedelta(days=7)]

    async def options(db, name, expiry, bounds):
        step = 50 if name == "NIFTY" else 100
        return [SimpleNamespace(token=f"{name}-{expiry}-{strike}-{side}", symbol=side)
                for strike in range(bounds[0], bounds[1] + 1, step) for side in ("CE", "PE")]

    async def subscribe(exchange, tokens):
        assert exchange == "NFO" and len(tokens) <= 50
        assert sent.isdisjoint(tokens)
        batches.append(len(tokens))
        sent.update(tokens)

    async def unsubscribe(exchange, tokens):
        assert exchange == "NFO" and len(tokens) <= 50
        sent.difference_update(tokens)

    monkeypatch.setattr(mm, "AsyncSessionLocal", session)
    monkeypatch.setattr(mm, "get_active_expiries", expiries)
    monkeypatch.setattr(mm, "get_option_tokens", options)
    monkeypatch.setattr(mm, "tick_writer", Mock())
    monkeypatch.setattr(mm, "redis_cache", SimpleNamespace(get_ltp=AsyncMock(side_effect=prices.get)))
    monkeypatch.setattr(mm, "market_feed", SimpleNamespace(
        sent_nfo=lambda: list(sent), send_subscribe=subscribe, send_unsubscribe=unsubscribe))

    async def run():
        await manager._refresh_watchlist(NOW)
        initial = sent.copy()
        await manager._refresh_watchlist(NOW)
        assert sum(batches) == 168
        prices[mm.settings.NIFTY_TOKEN] += 450
        await manager._refresh_watchlist(NOW)
        assert batches[-1] == 36 and initial <= sent
        sent.remove(next(iter(manager._watch_tokens)))
        await manager._refresh_watchlist(NOW)
        assert batches[-1] == 1 and len(sent) == 205
        await manager._refresh_watchlist(NOW + timedelta(days=1))
        assert "future" in sent and not any("2026-12-21" in t for t in sent)
        assert manager._watch_tokens <= sent
        assert any("2026-12-28" in t for t in sent)

    asyncio.run(run())


def test_future_tick_audited_but_never_published(monkeypatch):
    manager = mm.MarketManager()
    writer = SimpleNamespace(push=AsyncMock())
    monkeypatch.setattr(mm, "tick_writer", writer)
    tick = mm.TickData("X", "NFO", 100, exchange_ts=int(NOW.timestamp()*1000)+100, received_at=NOW)
    asyncio.run(manager._on_tick(tick))
    writer.push.assert_awaited_once_with(tick)
    assert manager.future_quotes == manager.cache_rejections == 1
    assert not manager._published


def test_warmup_only_when_candles_complete():
    chain = dict(contracts=84, expiries=["a", "b"], lots=[65], gaps=0,
                 completed_today=5, quotes={}, usable=1)
    block = dict(code="INSUFFICIENT_CANDLES", severity="blocking", underlying="NIFTY", message="warming")
    state = dict(backend=dict(status="ok", redis="ok", session_valid=True,
                              feed_connected=True, subscriptions=209),
                 market=dict(status="OK"), chain={"NIFTY": chain},
                 runner=dict(runner_running=True, blockers=[block]),
                 worker=dict(state="Monitoring", updated=NOW.isoformat()),
                 current=dict(profile={}), trial=dict(profile={}))
    assert not observer.health_checks(state, NOW)
    chain["completed_today"] = 4
    assert any("warming" in s for s in observer.health_checks(state, NOW))
    chain.update(completed_today=20, gaps=1)
    assert any("missing" in s for s in observer.health_checks(state, NOW))
    chain["gaps"] = 0
    assert any("warming" in s for s in observer.health_checks(state, NOW + timedelta(minutes=15)))
