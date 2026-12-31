"""Regression cases from the 31 December 2026 session. No live storage or broker."""
from copy import deepcopy
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.services.market_data import market_manager as mm


# Local OHLCV and the broker's native OHLCV (futures volume in lots).
CASES = [
    ("26000", "NIFTY", 1, "12:13",
     [25067.15, 25070, 25063.95, 25065.2, 0], [25067.15, 25073.2, 25063.95, 25072.9, 0],
     ["high", "close"]),
    ("26009", "BANKNIFTY", 1, "12:13",
     [62390.3, 62390.75, 62364.4, 62368.25, 0], [62390.3, 62390.75, 62362.75, 62386.4, 0],
     ["low", "close"]),
    ("54749", "NIFTY25JAN27FUT", 65, "09:15",
     [25204.8, 25220, 25173.3, 25183, 47645], [25170.1, 25224.9, 25170.1, 25184.5, 692],
     ["open", "high", "low", "close", "volume"]),
    ("54749", "NIFTY25JAN27FUT", 65, "12:13",
     [25221, 25221, 25215, 25216.5, 2665], [25217, 25220, 25215, 25218, 42],
     ["open", "high", "close", "volume"]),
    ("54746", "BANKNIFTY25JAN27FUT", 30, "09:15",
     [62890, 62890, 62650, 62815.6, 5280], [62890, 62890, 62650, 62815.6, 173],
     ["volume"]),
    ("54746", "BANKNIFTY25JAN27FUT", 30, "12:13",
     [62785.2, 62785.2, 62780, 62780, 60], [62780, 62780, 62780, 62780, 2],
     ["open", "high"]),
]


def session(monkeypatch, case):
    token, symbol, lot, minute, live, broker, fields = case
    at = datetime.fromisoformat("2026-12-31T" + minute + ":00+05:30")
    opening = at.replace(hour=9, minute=15)
    rows = {}
    for i in range(int((at - opening).total_seconds() // 60) + 1):
        t = opening + timedelta(minutes=i)
        rows[t] = dict(zip(("open", "high", "low", "close", "volume"), live),
                       symbol=symbol, token=token, timestamp=t.isoformat())
    original = deepcopy(rows)
    read = AsyncMock(return_value=rows)
    get = AsyncMock(return_value=[[at.isoformat(), *broker]])
    monkeypatch.setattr(mm, "_read_session_rows", read)
    monkeypatch.setattr(mm.angel_client, "get_candle_data", get)
    monkeypatch.setattr(mm.redis_cache, "get_candles", AsyncMock(return_value=list(rows.values())))
    monkeypatch.setattr(mm.redis_cache, "merge_history", AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr(mm, "fill_ohlc_gaps", AsyncMock(side_effect=AssertionError))
    audit, status = {at}, {}

    async def check(seconds):
        n = await mm.recover_session_minutes(
            token, symbol, at + timedelta(minutes=3, seconds=seconds),
            exchange="NFO" if lot > 1 else "NSE", lot_size=lot, audit=audit, status=status)
        assert n == 0 and rows == original
        assert not status.get("error")

    return check, status, at.isoformat(), get


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES, ids=[c[1] + "-" + c[3] for c in CASES])
async def test_dispute_rechecked_without_replacing_live_bar(monkeypatch, case):
    check, status, key, get = session(monkeypatch, case)
    await check(0)
    assert status["discrepancies"][key] == case[-1]
    await check(30)
    assert get.await_count == 1
    await check(60)
    await check(120)
    assert get.await_count == 2
    result = status["reconciliation"][key]
    assert result["state"] == "confirmed_difference"
    assert status["discrepancies"][key] == case[-1]
    assert list(result["live"].values()) == case[4]
    assert list(result["broker"].values()) == [*case[5][:4], case[5][4] * case[2]]


@pytest.mark.asyncio
async def test_revised_history_must_match_twice_to_clear(monkeypatch):
    check, status, key, get = session(monkeypatch, CASES[0])
    await check(0)
    get.return_value = [[key, *CASES[0][4]]]
    await check(60)
    assert key in status["discrepancies"]
    await check(120)
    assert not status["discrepancies"]
    result = status["reconciliation"][key]
    assert result["state"] == "matched"
    assert result["first_broker"]["close"] == 25072.9


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["empty", "invalid", "timeout"])
async def test_recheck_failure_keeps_dispute_and_limits_retries(monkeypatch, failure):
    check, status, key, get = session(monkeypatch, CASES[0])
    await check(0)
    if failure == "timeout":
        get.side_effect = TimeoutError()
    else:
        get.return_value = [] if failure == "empty" else [[key, 10, 5, 20, 7, 0]]
    for minute in range(1, 12):
        await check(60 * minute)
    assert get.await_count == 4
    assert status["discrepancies"][key] == ["high", "close"]
    assert status["reconciliation"][key]["state"] == "unresolved"


@pytest.mark.asyncio
async def test_restart_restores_only_same_day_same_instrument(monkeypatch, tmp_path):
    check, status, key, get = session(monkeypatch, CASES[0])
    await check(0)
    at = datetime.fromisoformat(key)
    manager = mm.MarketManager()
    monkeypatch.setattr(mm.settings, "LOG_DIR", str(tmp_path))
    anchors = [("26000", "NIFTY", "NSE")]
    status.update(day=str(at.date()), symbol="NIFTY", error="TimeoutError")
    manager._save_reconciliation("26000", status)
    other = mm.MarketManager()
    other._load_reconciliation(anchors, at.date() + timedelta(days=1))
    other._load_reconciliation([("26009", "NIFTY", "NSE")], at.date())
    assert not other.recovery
    other._load_reconciliation(anchors, at.date())
    restored = other.recovery["NIFTY"]
    assert restored["discrepancies"] == status["discrepancies"]
    assert "error" not in restored
    status.clear()
    status.update(restored)
    await check(60)
    assert status["reconciliation"][key]["state"] == "confirmed_difference"


@pytest.mark.asyncio
async def test_repeated_history_changes_stay_unresolved(monkeypatch):
    check, status, key, get = session(monkeypatch, CASES[0])
    await check(0)
    for n in range(1, 4):
        get.return_value = [[key, 25067, 25074, 25063, 25065 + n, 0]]
        await check(n * 60)
    assert status["reconciliation"][key]["state"] == "unresolved"
    assert key in status["discrepancies"]


def test_health_distinguishes_reconciled_history_from_unverified_minutes():
    from scripts.intelligence import candle_alerts

    key = "2026-12-31T12:13:00+05:30"
    data = {"NIFTY": {"discrepancies": {key: ["close"]}}}
    assert candle_alerts(data)
    data["NIFTY"]["reconciliation"] = {key: {"state": "confirmed_difference"}}
    assert candle_alerts(data) == ["NIFTY: 1 live candle differs from confirmed broker history"]
    data["NIFTY"]["discrepancies"].clear()
    assert not candle_alerts(data)
    data["NIFTY"]["unconfirmed"] = 1
    assert candle_alerts(data)


def test_corrupt_saved_evidence_keeps_alert_without_blocking_feed(tmp_path, monkeypatch):
    import json
    from app.services.market_data.delivery_audit import blocks_live_feed
    from scripts.intelligence import candle_alerts

    day = datetime(2026, 12, 31).date()
    monkeypatch.setattr(mm.settings, "LOG_DIR", str(tmp_path))
    path = tmp_path / f"candle-audit-{day}-26000.json"
    path.write_text(json.dumps(dict(day=str(day), token="26000", symbol="NIFTY",
                                    discrepancies={}, reconciliation={
                                        "2026-12-31T09:15:00+05:30": {
                                            "checked": "2026-12-31T09:20:00+05:30",
                                            "state": "pending"}})), encoding="utf8")
    manager = mm.MarketManager()
    manager._load_reconciliation([("26000", "NIFTY", "NSE")], day)
    assert candle_alerts(manager.recovery)
    assert not blocks_live_feed(manager.recovery)
    assert not manager.recovery["NIFTY"].get("reconciliation")


def test_snapshot_write_failure_is_visible_without_a_feed_error(tmp_path, monkeypatch):
    from app.services.market_data.delivery_audit import blocks_live_feed
    from scripts.intelligence import candle_alerts

    folder = tmp_path / "not-a-directory"
    folder.write_text("unavailable", encoding="utf8")
    monkeypatch.setattr(mm.settings, "LOG_DIR", str(folder))
    status = dict(day="2026-12-31", symbol="NIFTY", discrepancies={}, reconciliation={})
    mm.MarketManager()._save_reconciliation("26000", status)
    assert candle_alerts({"NIFTY": status})
    assert not blocks_live_feed({"NIFTY": status})
