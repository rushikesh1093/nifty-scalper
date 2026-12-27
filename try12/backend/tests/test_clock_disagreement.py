"""Isolated clock qualification checks. Never invoke a host time command."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.services.market_data import clock_health as ch
from app.services.market_data.admission import rejection
from tests.test_clock_readiness import GOOD, OPEN, gate, rig
from tests.test_delivery_quality import clock_report


async def qualify(check):
    for second in (0, 30):
        assert await check(second) == "clock_recovering"
    assert await check(60) is None


async def test_age_expires_between_probes_and_needs_recovery(rig):
    monitor, check, clock = rig
    await qualify(check)
    clock.t = 90
    now = OPEN + timedelta(seconds=90)
    await monitor.sample_once(now, lambda: GOOD, lambda: ch.parse_status(clock_report(age=594)))
    clock.t = 96
    assert gate(monitor, now + timedelta(seconds=6)) is None
    clock.t = 97
    status = monitor.status(local=now+timedelta(seconds=7))
    assert status["effective_sync_age_s"] == 601 and status["synced"] is False
    assert status["sync_age_s"] == 594 and status["clock_faults"] == ["sync_expired"]
    assert gate(monitor, now+timedelta(seconds=7)) == "clock_unverified"
    for second in (120, 150):
        assert await check(second) == "clock_recovering"
    assert await check(180) is None


async def test_expired_gap_without_dashboard(rig):
    monitor, check, clock = rig
    await qualify(check)
    clock.t = 90
    await monitor.sample_once(OPEN+timedelta(seconds=90), lambda: GOOD,
                              lambda: ch.parse_status(clock_report(age=599)))
    assert await check(120) == "clock_recovering"
    assert monitor.recovery.good == 1


async def test_step_seen_at_entry_before_next_windows_check(rig, monkeypatch):
    monitor, check, clock = rig
    await qualify(check)
    clock.t = 61
    monkeypatch.setattr(ch.time, "time", lambda: OPEN.timestamp()+clock.t-0.15467)
    assert gate(monitor, OPEN+timedelta(seconds=61)) == "clock_unverified"
    assert monitor.recovery.good == 0
    assert monitor.status()["wall_step_ms"] == -154.67


@pytest.mark.parametrize("token", ["26000", "other"])
async def test_diluted_burst_cannot_go_unnoticed(rig, token):
    monitor, check, clock = rig
    await qualify(check)
    clock.t = 61
    stamp = OPEN+timedelta(seconds=61)
    tick = SimpleNamespace(token=token, received_at=stamp,
                           exchange_ts=int(stamp.timestamp()*1000)+244)
    for i in range(10):
        monitor.record(tick)
    assert monitor.recovery.good == 0
    assert rejection(stamp, tick.exchange_ts, 10) == "future"
    tick.exchange_ts -= 250
    for i in range(2000):
        monitor.record(tick)
    status = monitor.status(local=stamp)
    assert not status["future_warning"]
    assert status["last_qualification_loss"]["lead_ms"] == 244
    assert gate(monitor, stamp) == "clock_recovering"
    assert await check(90) == "clock_recovering"
    assert await check(120) == "clock_recovering"
    assert await check(150) is None


async def test_isolated_future_tick_not_admitted_or_escalated(rig):
    monitor, check, clock = rig
    await qualify(check)
    clock.t = 62
    stamp = OPEN+timedelta(seconds=62)
    tick = SimpleNamespace(token="26000", received_at=stamp, exchange_ts=int(stamp.timestamp()*1000)+1)
    monitor.record(tick)
    assert rejection(stamp, tick.exchange_ts, 1) == "future"
    assert gate(monitor, stamp) is None
    tick.exchange_ts += 1000
    monitor.record(tick)
    assert monitor.recovery.good == 0 and gate(monitor, stamp) == "future_ticks"


async def test_concurrent_faults_precision_and_original_times(rig):
    monitor, check, clock = rig
    clock.t = 0
    stamp = OPEN - timedelta(milliseconds=150)
    ms = int(OPEN.timestamp()*1000)
    for x in [ms]*5 + [ms+95]*5:
        tick = SimpleNamespace(token="26000", received_at=stamp, exchange_ts=x)
        monitor.record(tick)
        assert (tick.received_at, tick.exchange_ts) == (stamp, x)
    await monitor.sample_once(OPEN, lambda: GOOD, lambda: ch.parse_status(clock_report("0.1546704")))
    report = monitor.status(local=OPEN, details=True)
    assert report["clock_faults"] == ["host_offset", "exchange_ahead"]
    assert report["offset_ms"] == 154.67
    stream = report["streams_60s"]["26000"]
    assert stream["name"] == "NIFTY"
    assert stream["subsecond_future"] == stream["whole_second_future"] == 5
    assert stream["subsecond_lead"]["median_lead_ms"] == 245
    assert stream["whole_second_lead"]["median_lead_ms"] == 150
    assert gate(monitor, OPEN) == "future_ticks"
