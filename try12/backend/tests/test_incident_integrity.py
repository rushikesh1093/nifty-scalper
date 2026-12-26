"""Offline regressions based on the Dec 24 incident. No runtime stores."""
import asyncio
import sqlite3
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.broker import angel_client as ac
from app.services.market_data import feed_guard as fg
from app.services.market_data.clock_health import ClockHealth
from app.services.market_data.delivery_audit import blocks_live_feed
from app.services.replay.data_loader import DayData
from app.services.replay.ports_impl import ReplayClock, ReplayMarketData
from scripts import intelligence as intel
from tests.test_feed_recovery import BASE, tick
from tests.test_live_hardening import _Resp, _client_with


async def test_replay_never_resurrects_rejected_ticks_or_loses_depth():
    stamp = int(BASE.timestamp() * 1000)
    def row(ms, offset):
        return dict(token="1", timestamp=BASE + timedelta(milliseconds=ms),
                    exchange_ts=stamp + offset, ltp=100 + ms, best_bid_qty=65, best_ask_qty=130)

    day = DayData(BASE.date(), ticks={"1": [
        row(0, 0), row(10, 250), row(30, 20), row(25, 21), row(31, 19),
    ]})
    clock = ReplayClock(BASE)
    market = ReplayMarketData(clock, spot_tokens={}, vix_token="v", max_bracket_gap_s=60)
    market.load_day(day)
    clock.set(BASE + timedelta(milliseconds=15))
    assert (await market.get_tick("1"))["ltp"] == 100
    clock.set(BASE + timedelta(seconds=1))
    quote = await market.get_tick("1")
    assert quote["ltp"] == 130 and quote["exchange_ts"] == stamp + 20
    assert (quote["best_bid_qty"], quote["best_ask_qty"]) == (65, 130)
    assert market.rejected == {"future": 1, "receipt_regression": 1, "exchange_regression": 1}
    assert len(day.ticks["1"]) == 5


def test_frame_silence_vs_clock_rejections(monkeypatch):
    clock = SimpleNamespace(t=0, now=lambda tz: BASE)
    clock.monotonic = lambda: clock.t
    monkeypatch.setattr(fg, "time", clock)
    monkeypatch.setattr(fg, "datetime", clock)
    guard = fg.FeedGuard()
    guard.configure([(tick().token, "NIFTY", "NSE")])
    guard.connected()
    guard.frame(b"tick")
    guard.observe(tick())
    for n in range(1, 31):
        clock.t = n
        guard.frame(b"future")
        guard.observe(tick(-245))
        assert not guard.should_recycle()
    guard.observe(tick())
    clock.t += 3
    guard.frame("pong")
    assert not guard.should_recycle() and guard.stale
    assert guard.status()["binary_age_s"] == 3
    clock.t += 2
    assert guard.should_recycle() and guard.last_reason == "binary_silence"
    guard.connected()
    assert guard.stale and guard.status()["pong_age_s"] is None
    guard.observe(tick())
    assert not guard.stale and guard.generation == 2


def test_clock_records_precision_and_unknown_exchange_times():
    health = ClockHealth()
    for stamp in (0, 1000, 1250):
        q = tick()
        q.exchange_ts = int(BASE.timestamp()) * 1000 + stamp if stamp else 0
        health.record(q)
    data = health.status()
    assert data["missing_exchange_60s"] == 1
    assert data["subsecond_future_60s"] == data["subsecond_60s"] == 1


async def test_body_throttle_cannot_become_empty_history(monkeypatch):
    response = _Resp(200)
    response.json = lambda: {"status": False, "message": "Too many requests", "data": []}
    _, calls, elapsed = _client_with(monkeypatch, [response, _Resp(200)])
    client = ac.AngelClient()
    with pytest.raises(ac.HistoryDeferred):
        await client.get_candle_data("NFO", "99", "ONE_MINUTE", "a", "b", option_repair=True)
    with pytest.raises(ac.HistoryDeferred):
        await client.get_candle_data("NSE", "1", "ONE_MINUTE", "a", "b")
    assert len(calls) == 1
    elapsed.append(65)
    assert await client.get_candle_data("NSE", "1", "ONE_MINUTE", "a", "b") == []
    assert ac.history_budget.status()["counts"]["throttled"] == 1


async def test_priority_reservation_and_rolling_limits():
    budget = ac.HistoryBudget(clock=lambda: 3600., store=None)
    send = AsyncMock(return_value=_Resp(200))
    budget.paused = True
    with pytest.raises(ac.HistoryDeferred):
        await budget.submit(send, True)
    send.assert_not_awaited()
    await budget.submit(send, False)
    assert budget.delay(3600, False) == 1
    budget.requests.clear()
    budget.requests.extend(range(3555, 3600))
    assert budget.delay(3600, False) == 15
    budget.requests.clear()
    budget.requests.extend(range(100, 2500))
    assert budget.delay(3600, False) == 100
    assert budget.delay(3700, False) == 0
    budget.background.append(3698)
    assert budget.delay(3700, True) == 8
    assert budget.delay(3700, False) == 0


async def test_throttle_visible_to_queued_request_before_lock_release():
    budget = ac.HistoryBudget(clock=lambda: 0., store=None)
    async def limited():
        await asyncio.sleep(0)
        return _Resp(429)
    second = AsyncMock()
    result = await asyncio.gather(budget.submit(limited, False), budget.submit(second, True),
                                  return_exceptions=True)
    assert all(isinstance(r, ac.HistoryDeferred) for r in result)
    second.assert_not_awaited()
    assert not budget.lock.locked() and budget.urgent == 0


def test_missing_anchor_is_distinct_from_deferred_comparison():
    row = dict(error="HistoryDeferred", missing=0, comparison_only=True)
    assert not blocks_live_feed({"x": row})
    assert blocks_live_feed({"x": dict(row, missing=1)})


def test_midday_fault_remains_in_report_after_recovery():
    db = sqlite3.connect(":memory:")
    db.executescript(intel.DDL)
    start = BASE.replace(hour=9, minute=15, second=0, microsecond=0)
    evidence = dict(clock={"state": "observed"}, delivery={"stale": False})
    for i in range(375):
        evidence["clock"]["future_warning"] = i == 185
        intel.capture_integrity(db, start + timedelta(minutes=i), evidence)
    summary = intel.integrity_summary(db, start, evidence)
    assert summary["first_faults"] == {"Future tick burst": (start + timedelta(minutes=185)).isoformat()}
    assert summary["longest_gap_s"] == 60
    db.close()


def test_missing_samples_and_restored_outage_are_not_clear():
    with sqlite3.connect(":memory:") as db:
        db.executescript(intel.DDL)
        outage = BASE.isoformat()
        evidence = {"delivery": {"stale": False, "outages": [
            {"start": outage, "outcome": "restored"}]}}
        intel.capture_integrity(db, BASE, evidence)
        faults = intel.integrity_summary(db, BASE, evidence)["first_faults"]
        assert faults["Required stream outage"] == outage
        assert "Integrity monitoring gap over 120 seconds" in faults
        assert "Clock unverified or drifting" in faults
    db.close()


def test_handshake_requires_fresh_anchors_again(monkeypatch):
    monkeypatch.setattr(fg, "datetime", SimpleNamespace(now=lambda tz: BASE))
    guard = fg.FeedGuard()
    guard.configure([(tick().token, "NIFTY", "NSE"), ("77", "FUT", "NFO")])
    guard.connected()
    guard.observe(tick())
    guard.connected()
    guard.observe(tick())
    assert guard.stale and guard.status()["awaiting_streams"] == ["77"]
    future = tick(-240)
    future.token = "77"
    guard.observe(future)
    assert guard.stale
    current = tick()
    current.token = "77"
    guard.observe(current)
    assert not guard.stale


async def test_unsuccessful_history_cannot_masquerade_as_empty():
    failed = _Resp(200)
    failed.json = lambda: {"status": False, "message": "Unknown problem", "data": []}
    budget = ac.HistoryBudget(store=None)
    with pytest.raises(ValueError):
        await budget.submit(AsyncMock(return_value=failed), False)
    assert budget.status()["counts"]["errors"] == 1
    assert not budget.urgent and not budget.lock.locked()
