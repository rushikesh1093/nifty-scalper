"""Offline clock readiness and restart checks. Only tmp_path receives samples."""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services.market_data import clock_health as ch
from app.services.market_data.clock_journal import IST, Recovery
from app.services.market_data.entry_health import entry_block
from tests.test_delivery_quality import clock_report

OPEN = datetime(2026, 12, 24, 9, 15, tzinfo=IST)
ANCHORS = [("26000", "NIFTY", "NSE")]
GOOD = dict(stale=False, generation=1, outages=[], awaiting_streams=[])


def gate(m, now, delivery=GOOD):
    return entry_block(True, True, True, delivery, dict(running=True, degraded=False),
                       m.status(local=now), {})


@pytest.fixture
def rig(tmp_path, monkeypatch):
    elapsed = SimpleNamespace(t=0)
    monkeypatch.setattr(ch, "time", SimpleNamespace(monotonic=lambda: elapsed.t,
                        time=lambda: OPEN.timestamp() + elapsed.t))
    monitor = ch.ClockHealth()
    monitor.begin(tmp_path)
    monitor.track(ANCHORS)

    async def check(sec, offset="0.012", future=0, delivery=GOOD, ticks=20):
        elapsed.t = sec
        now = OPEN + timedelta(seconds=sec)
        for n in range(ticks):
            monitor.record(SimpleNamespace(received_at=now, token="26000",
                           exchange_ts=int(now.timestamp()*1000) + (132 if n < future else -10)))
        def reader():
            if offset is None:
                raise OSError("offline")
            return ch.parse_status(clock_report(offset))
        await monitor.sample_once(now, lambda: delivery, reader)
        return gate(monitor, now, delivery)

    return monitor, check, elapsed


async def test_preopen_records_failures_and_missed_slots(rig, tmp_path):
    m, check, _ = rig
    await check(-1800)
    await check(-300, None)
    await check(-270)
    assert m.daily["checks"] == {"08:45": "ok", "09:00": "missed", "09:10": "clock_unverified"}
    assert m.recovery.good == 0
    assert await check(0) == "clock_recovering"
    assert await check(30) == "clock_recovering"
    assert await check(60) is None
    rows = [json.loads(line) for line in next(tmp_path.rglob("*.jsonl")).read_text().splitlines() if line]
    assert rows[1]["clock"]["error"] == "OSError"
    assert rows[-1]["clock"]["streams_60s"]["26000"]["median_lead_ms"] == -10
    assert m.daily["seconds"] == {"clock_recovering": 60}


@pytest.mark.parametrize("offset,expected", [("0.1546704", "clock_unverified"),
                                           ("-0.050", "clock_unverified"), (None, "clock_unverified")])
async def test_clock_fault_and_recovery(rig, offset, expected):
    m, check, elapsed = rig
    for t in (0, 30, 60):
        await check(t)
    assert await check(90, offset) == expected
    for t in (120, 150):
        assert await check(t) == "clock_recovering"
    assert await check(180) is None
    elapsed.t += 46
    assert gate(m, OPEN + timedelta(seconds=226)) == "clock_recovering"
    assert await check(240) == "clock_recovering"
    assert await check(270) == "clock_recovering"
    assert await check(300) is None


async def test_future_window_and_reconnect_reset(rig):
    m, check, _ = rig
    for t in (0, 30, 60):
        await check(t)
    assert await check(90, future=10) == "future_ticks"
    assert await check(120) == "future_ticks"
    assert await check(150) == "clock_recovering"
    assert await check(180) == "clock_recovering"
    assert await check(210) is None
    restored = dict(GOOD, generation=2)
    assert gate(m, OPEN + timedelta(seconds=211), restored) == "clock_recovering"
    assert await check(240, delivery=restored) == "clock_recovering"
    assert await check(270, delivery=restored) == "clock_recovering"
    assert await check(300, delivery=restored) is None
    assert await check(330, delivery=dict(restored, stale=True)) == "delivery_stale"
    assert m.daily["seconds"]["future_ticks"] == 60


async def test_restart_no_stale_pass_and_no_gap_credit(rig, tmp_path):
    m, check, _ = rig
    for t in (0, 30, 60):
        await check(t)
    with next(tmp_path.rglob("*.jsonl")).open("a") as f:
        f.write('{"partial":')
    m.begin(tmp_path)
    m.track(ANCHORS)
    assert await check(300) == "clock_recovering"
    assert m.daily["samples"] == 4 and m.daily["unknown_s"] == 240
    assert m.daily["invalid_records"] == 1
    assert await check(330, ticks=0) == "clock_recovering"
    assert await check(360, ticks=0) == "clock_recovering"
    assert m.recovery.good == 0


async def test_storage_error_visible_and_retried(rig, monkeypatch):
    m, check, _ = rig
    with monkeypatch.context() as local:
        def fail(row):
            raise OSError("disk unavailable")
        local.setattr(m.journal, "append", fail)
        await check(0)
        assert m.status(local=OPEN)["journal_error"] == "OSError"
    await check(30)
    assert m.write_error is None and m.daily["unknown_s"] == 30


def test_duplicate_samples_and_day_rollover():
    r = Recovery()
    for n in (0, 1, 2, 30):
        r.observe(OPEN, n, None)
    assert not r.ready(OPEN, 30)
    r.observe(OPEN, 60, None)
    assert r.ready(OPEN, 60)
    assert not r.ready(OPEN+timedelta(days=1), 60)
    r.observe(OPEN, 61, "clock_step")
    assert not r.ready(OPEN, 61)


async def test_all_preopen_slots_and_overnight_boundary(rig, tmp_path):
    m, check, _ = rig
    for t in (-1800, -900, -300):
        await check(t)
    assert list(m.daily["checks"].values()) == ["ok"] * 3
    for t in (0, 30, 60):
        await check(t)
    await check(22500)
    assert m.daily["unknown_s"] == 22440
    assert m.recovery.good == 0
    assert await check(86400) == "clock_recovering"
    assert set(m.daily["checks"].values()) == {"missed"}
    assert len(list(tmp_path.rglob("*.jsonl"))) == 2


async def test_repeated_dashboard_reads_cannot_restore_entry(rig):
    m, check, _ = rig
    await check(0)
    for _ in range(40):
        assert gate(m, OPEN) == "clock_recovering"
    assert m.recovery.good == 1
    await check(30)
    assert await check(60) is None
    assert await check(90, delivery=dict(GOOD, awaiting_streams=["26000"])) == "clock_recovering"
    assert m.recovery.good == 0
