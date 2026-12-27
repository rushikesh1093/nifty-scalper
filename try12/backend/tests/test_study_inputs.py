"""December 24 synthetic inputs. No service, instrument sync or real account."""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.market_data import study_collector as sc, study_inputs as si
from app.services.market_data.timestamps import IST
from app.research.study_session import analyze

NOW = datetime(2026, 12, 24, 12, 40, 2, tzinfo=IST)
EXP = NOW.date() + timedelta(days=5)
SPOT = sc.settings.NIFTY_TOKEN


def quote(token, price, age=0):
    at = NOW - timedelta(seconds=age)
    return dict(token=token, ts=at.isoformat(), exchange_ts=int(at.timestamp()*1000),
                exchange="NFO" if token in ("CE", "PE") else "NSE",
                ltp=price, oi=100 if token == "CE" else 125, volume=300,
                best_bid=price-1, best_ask=price+1)


@pytest.fixture
def rig(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)
    monkeypatch.setattr(sc, "datetime", Clock)
    collector = sc.StudyCollector()
    ticks = {t: quote(t, p) for t, p in ((SPOT, 25300), ("CE", 180), ("PE", 181), (sc.VIX_TOKEN, 14))}
    inst = {s: Row(token=s, strike=25300, option_type=s, expiry=EXP, name="NIFTY",
                   symbol="SAMPLE"+s, exchange="NFO", is_active=True) for s in ("CE", "PE")}
    collector._atm_contracts = AsyncMock(return_value=(EXP, inst))
    bars = [dict(timestamp=(NOW.replace(second=0)-timedelta(minutes=i)).isoformat(),
                 token=SPOT, interval="ONE_MINUTE", open=25200, low=25100, high=25300,
                 close=25300-i, volume=10) for i in range(30, 0, -1)]
    db = MagicMock()
    db.commit = AsyncMock()
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = db
    monkeypatch.setattr(sc, "AsyncSessionLocal", factory)
    monkeypatch.setattr(sc.redis_cache, "get_tick", AsyncMock(side_effect=ticks.get))
    monkeypatch.setattr(sc.redis_cache, "get_candles", AsyncMock(return_value=bars))

    async def take():
        db.reset_mock()
        await collector._take_snapshot("NIFTY")
        db.commit.assert_awaited_once()
        row = db.add.call_args.args[0]
        row.chain_snapshot = json.loads(json.dumps(row.chain_snapshot))
        assert si.unavailable(row) == collector.iv_status["NIFTY"]["unavailable"]
        return row

    return Row(ticks=ticks, inst=inst, bars=bars, take=take, collector=collector, db=db)


async def test_fresh(rig):
    f = await rig.take()
    assert not si.unavailable(f)
    assert (f.spot_ltp, f.atm_strike, f.atm_ce_ltp, f.atm_pe_ltp) == (25300, 25300, 180, 181)
    assert (f.atm_ce_iv, f.atm_pe_iv, f.atm_straddle_val, f.vix_snapshot) == (15.06, 15.14, 361, 14)
    assert (f.atm_ce_spread, f.atm_pe_volume, f.pcr_oi, f.ce_oi_change) == (2, 300, 1.25, 0)
    assert f.vwap and f.ema9 and f.rsi14 is not None
    assert f.spot_5m_return == round(500/25295, 3)
    assert f.spot_15m_return == round(1500/25285, 3)
    rig.ticks["CE"]["oi"] = 130
    assert (await rig.take()).ce_oi_change == 30


@pytest.mark.parametrize("token", [SPOT, "CE", "PE", sc.VIX_TOKEN])
@pytest.mark.parametrize("fault,expected", [
    ("old", "stale_tick"), ("missing", "missing_tick"), ("wrong", "wrong_token"),
    ("future", "invalid_or_future_time"), ("old_exchange", "stale_tick"),
    ("no_token", "missing_token"), ("no_ts", "missing_receipt_time"),
    ("no_exchange_ts", "missing_exchange_time"), ("exchange", "wrong_exchange"),
    ("nan", "invalid_price")])
async def test_failed_dependency(rig, token, fault, expected):
    tick = rig.ticks[token]
    if fault == "old":
        rig.ticks[token] = quote(token, tick["ltp"], 180)
    elif fault == "missing":
        del rig.ticks[token]
    elif fault == "wrong":
        tick["token"] = "other"
    elif fault == "future":
        tick["exchange_ts"] += 1
    elif fault == "old_exchange":
        tick["exchange_ts"] -= 121000
    elif fault.startswith("no_"):
        del tick[fault[3:]]
    elif fault == "exchange":
        tick["exchange"] = "BSE"
    else:
        tick["ltp"] = float("nan")
    f = await rig.take()
    key = {SPOT: "spot", sc.VIX_TOKEN: "vix"}.get(token, token.lower())
    assert si.unavailable(f)[key] == expected
    if token == sc.VIX_TOKEN:
        assert f.vix_snapshot is None and f.atm_straddle_val == 361
        return
    assert f.vix_snapshot == 14 and f.atm_straddle_val is None and f.pcr_oi is None
    if token == SPOT:
        assert all(getattr(f, key) is None for key in (
            "spot_ltp", "atm_strike", "spot_5m_return", "spot_15m_return", "spot_vs_vwap_pct",
            "ema9", "rsi14", "atm_ce_ltp", "atm_pe_ltp", "ce_oi_change", "pe_oi_change"))
        rig.collector._atm_contracts.assert_not_awaited()
    else:
        assert f.spot_ltp == 25300
        assert all(getattr(f, "atm_"+key+"_"+suffix) is None for suffix in ("ltp", "iv", "spread", "volume"))
        assert getattr(f, key+"_oi_change") is None
        assert (f.atm_pe_iv if key == "ce" else f.atm_ce_iv) > 0


@pytest.mark.parametrize("field,bad", [("strike", 25350), ("option_type", "PE"),
    ("expiry", "2026-12-31"), ("underlying", "BANKNIFTY"), ("symbol", "OTHER")])
async def test_wrong_contract_metadata(rig, field, bad):
    rig.ticks["CE"][field] = bad
    f = await rig.take()
    assert f.atm_ce_ltp is None and si.unavailable(f)["ce"] == "wrong_"+field
    assert f.atm_pe_ltp == 181 and f.atm_straddle_val is None


async def test_wrong_master_and_missing_contract(rig):
    rig.inst["CE"].name = "BANKNIFTY"
    rig.inst["PE"] = None
    f = await rig.take()
    assert si.unavailable(f)["ce"] == "wrong_name"
    assert si.unavailable(f)["pe"] == "missing_contract"
    assert not f.atm_ce_iv and not f.atm_pe_iv


async def test_oi_isolation_and_missing_expiry(rig):
    await rig.take()
    rig.ticks["CE"]["oi"] = None
    f = await rig.take()
    assert f.ce_oi_change is None and f.pcr_oi is None and f.atm_straddle_val == 361
    rig.ticks["CE"]["oi"] = 200
    assert (await rig.take()).ce_oi_change == 0
    rig.ticks[SPOT]["ltp"] = 25350
    for inst in rig.inst.values():
        inst.strike = 25350
    rig.ticks["CE"]["oi"] = 300
    assert (await rig.take()).ce_oi_change == 0
    rig.collector._atm_contracts.return_value = (None, {})
    f = await rig.take()
    assert f.spot_ltp and not f.atm_ce_ltp and si.unavailable(f)["atm"] == "missing_expiry"


@pytest.mark.parametrize("fault", ["wrong", "stale", "incomplete"])
async def test_bad_candles_only_affect_candle_fields(rig, fault):
    if fault == "wrong":
        rig.bars[-1]["token"] = "other"
    elif fault == "stale":
        rig.bars.pop()
    else:
        rig.bars[-1]["quality"] = dict(incomplete=True)
    f = await rig.take()
    assert f.atm_straddle_val and f.spot_ltp
    assert f.vwap is f.spot_vs_vwap_pct is f.spot_5m_return is f.ema9 is None
    assert "indicators" in si.unavailable(f)


async def test_study_projection_and_legacy_rows(rig):
    rig.ticks["PE"] = None
    f = await rig.take()
    result = analyze(NOW.replace(second=0), 1, [], [f], [], None)
    row = result["snapshots"][0]
    assert row["unavailable"]["pe"] == "missing_tick" and row["straddle"] is None
    assert si.unavailable(Row()) is None
    assert si.unavailable(Row(chain_snapshot={"strikes": []})) is None


async def test_expires_while_loading(rig, monkeypatch):
    times = iter([NOW, NOW+timedelta(seconds=1)])
    monkeypatch.setattr(sc, "datetime", Row(now=lambda tz: next(times)))
    rig.ticks[SPOT] = quote(SPOT, 25300, 120)
    f = await rig.take()
    assert f.spot_ltp is f.atm_ce_ltp is f.atm_strike is None
    assert si.unavailable(f)["spot"] == "stale_tick"


async def test_invalid_order_of_timestamps_and_expiry(rig):
    rig.ticks["CE"]["ts"] = (NOW - timedelta(seconds=2)).isoformat()
    f = await rig.take()
    assert si.unavailable(f)["ce"] == "exchange_after_receipt"
    assert f.atm_ce_ltp is None and f.atm_straddle_val is None
    rig.collector._atm_contracts.return_value = (NOW.date()-timedelta(days=1), rig.inst)
    f = await rig.take()
    assert si.unavailable(f)["pe"] == "expired_contract"


async def test_bad_optional_fields(rig):
    rig.ticks["CE"].update(volume="bad", oi=-1)
    f = await rig.take()
    assert f.atm_ce_volume is f.ce_oi_change is f.pcr_oi is None
    assert f.atm_ce_iv and f.atm_straddle_val == 361
    assert si.unavailable(f)["ce_volume"] == "missing_or_invalid"


async def test_stale_vix_daily_skip(rig):
    rig.ticks[sc.VIX_TOKEN] = quote(sc.VIX_TOKEN, 14, 180)
    await rig.collector._fetch_vix()
    rig.db.add.assert_not_called()
    rig.db.commit.assert_not_awaited()


async def test_real_sqlite_projection(rig, tmp_path, monkeypatch):
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from app.db.models.instrument import Instrument, OptionType, InstrumentType
    from app.api.routes.trading import get_intraday_features

    engine = create_async_engine("sqlite+aiosqlite:///" + str(tmp_path / "features.sqlite3"))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Instrument.__table__.create)
            await conn.run_sync(sc.IntradayMarketFeature.__table__.create)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(sc, "AsyncSessionLocal", factory)
        monkeypatch.setattr(sc, "trading_day", NOW.date)
        async with factory() as db:
            for side in (OptionType.CE, OptionType.PE):
                db.add(Instrument(token=side.value, name="NIFTY", option_type=side,
                                  symbol="SAMPLE"+side.value, expiry=EXP, strike=25300,
                                  instrument_type=InstrumentType.OPTIDX))
            await db.commit()
        collector = sc.StudyCollector()
        rig.ticks["CE"] = quote("CE", 180, 180)
        await collector._take_snapshot("NIFTY")
        rig.ticks[SPOT] = None
        await collector._take_snapshot("NIFTY")
        async with factory() as db:
            rows = await get_intraday_features("NIFTY", NOW.date(), 10, db)
            assert len(rows) == 2
            a = next(row for row in rows if row["spot"] is not None)
            b = next(row for row in rows if row["spot"] is None)
            assert a["ce_ltp"] is a["straddle"] is a["pcr"] is None
            assert a["pe_ltp"] == 181 and a["unavailable"]["ce"] == "stale_tick"
            assert b["atm"] is b["pe_ltp"] is None
            assert b["unavailable"]["spot"] == "missing_tick"
    finally:
        await engine.dispose()
