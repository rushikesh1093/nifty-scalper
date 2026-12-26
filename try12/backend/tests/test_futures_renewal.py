import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock, call

import pytest

import app.services.market_data.market_manager as mm
from app.db.base import Base


MON = datetime(2026, 12, 28, 8, 30, tzinfo=mm.IST)
SPOT = ("26000", "NIFTY", "NSE")


@pytest.fixture
def manager(sqlite_db, monkeypatch):
    async def populate():
        async with sqlite_db() as db:
            conn = await db.connection()
            await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[mm.Instrument.__table__]))
            for name, prefix in [("NIFTY", "N"), ("BANKNIFTY", "B")]:
                for suffix, days in [("inactive", 0), ("other", 0), ("old", -4), ("1", 1), ("2", 30)]:
                    token = prefix + suffix
                    db.add(mm.Instrument(token=token, symbol=token+"FUT", name=name,
                                         expiry=MON.date()+timedelta(days=days),
                                         instrument_type=mm.InstrumentType.FUTIDX,
                                         exchange="NSE" if suffix == "other" else "NFO",
                                         is_active=suffix != "inactive"))
            await db.commit()

    asyncio.run(populate())
    monkeypatch.setattr(mm, "AsyncSessionLocal", sqlite_db)
    monkeypatch.setattr(mm, "redis_cache", AsyncMock())
    monkeypatch.setattr(mm, "tick_writer", Mock())
    monkeypatch.setattr(mm, "market_feed", Mock(sent_nfo=Mock(return_value=["B1", "N1"]),
                                               send_subscribe=AsyncMock(), send_unsubscribe=AsyncMock()))
    m = mm.MarketManager()
    m._anchors = [SPOT, ("N1", "N1FUT", "NFO"), ("B1", "B1FUT", "NFO")]
    m.clock = Mock()
    m._seed_one_token_exchange = AsyncMock()
    return m


def test_saturday_startup_bridges_sunday_until_monday(manager):
    saturday = MON - timedelta(days=2)
    rows = asyncio.run(manager._nearest_futures(saturday.date()))
    asyncio.run(manager._publish_futures(rows, saturday))
    assert mm.redis_cache.set.await_args_list == [
        call("fut_token:NIFTY", "N1", ttl=315000),
        call("fut_token:BANKNIFTY", "B1", ttl=315000)]


def test_monday_recreates_both_keys_without_resetting_evidence(manager):
    for dt in (MON - timedelta(days=1), MON - timedelta(seconds=1), MON.replace(hour=15)):
        asyncio.run(manager._refresh_futures(dt))
    mm.redis_cache.set.assert_not_awaited()
    for minutes in (0, 1, 75):
        asyncio.run(manager._refresh_futures(MON + timedelta(minutes=minutes)))
        ttl = 39*3600 + 1800 - 60*minutes
        assert mm.redis_cache.set.await_args_list[-2:] == [
            call("fut_token:NIFTY", "N1", ttl=ttl), call("fut_token:BANKNIFTY", "B1", ttl=ttl)]
    mm.market_feed.send_subscribe.assert_not_awaited()
    mm.market_feed.guard.configure.assert_not_called()
    manager.clock.track.assert_not_called()
    manager._seed_one_token_exchange.assert_not_awaited()


def test_rollover_after_expiry_retargets_repair_and_feed_once(manager):
    anchors = manager._anchors
    manager.recovery = {"N1FUT": {"error": "old"}, "NIFTY": {}}
    asyncio.run(manager._refresh_futures(MON + timedelta(days=1)))
    mm.market_feed.send_unsubscribe.assert_not_awaited()
    asyncio.run(manager._refresh_futures(MON + timedelta(days=2)))
    mm.market_feed.send_subscribe.assert_awaited_once_with("NFO", ["B2", "N2"])
    mm.market_feed.send_unsubscribe.assert_awaited_once_with("NFO", ["B1", "N1"])
    assert anchors == [SPOT, ("N2", "N2FUT", "NFO"), ("B2", "B2FUT", "NFO")]
    assert manager.recovery == {"NIFTY": {}}
    mm.market_feed.guard.configure.assert_called_once_with(anchors)
    manager.clock.track.assert_called_once_with(anchors)
    assert mm.redis_cache.set.await_args_list[-2:] == [
        call("fut_token:NIFTY", "N2", ttl=345600), call("fut_token:BANKNIFTY", "B2", ttl=345600)]
    mm.market_feed.sent_nfo.return_value = ["B2", "N2"]
    asyncio.run(manager._refresh_futures(MON + timedelta(days=2, minutes=1)))
    assert manager._seed_one_token_exchange.await_count == 2
    assert mm.tick_writer.register_symbol.call_count == 2


def test_failed_lookup_preserves_anchors_and_retries(manager, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(mm, "AsyncSessionLocal", Mock(side_effect=RuntimeError("offline")))
        asyncio.run(manager._refresh_futures(MON))
    mm.redis_cache.delete.assert_not_awaited()
    mm.market_feed.send_unsubscribe.assert_not_awaited()
    mm.market_feed.sent_nfo.return_value = ["N1"]
    asyncio.run(manager._refresh_futures(MON + timedelta(minutes=1)))
    mm.market_feed.send_subscribe.assert_awaited_once_with("NFO", ["B1"])
    assert mm.redis_cache.set.await_count == 2


def test_loop_retries_redis_outage_and_stops_on_cancellation(manager, monkeypatch):
    monkeypatch.setattr(mm, "datetime", Mock(now=Mock(return_value=MON), combine=datetime.combine,
                                             min=datetime.min))
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError()])
    monkeypatch.setattr(mm, "asyncio", Mock(sleep=sleep))
    mm.redis_cache.set.side_effect = [ConnectionError(), None, None]
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(manager._follow_futures())
    assert sleep.await_args_list == [call(60), call(60)]
    assert mm.redis_cache.set.await_count == 3


def test_empty_master_clears_expired_mappings(manager):
    asyncio.run(manager._refresh_futures(MON + timedelta(days=35)))
    assert manager._anchors == [SPOT]
    mm.redis_cache.delete.assert_has_awaits(
        [call("fut_token:NIFTY"), call("fut_token:BANKNIFTY")], any_order=True)
    mm.redis_cache.set.assert_not_awaited()
