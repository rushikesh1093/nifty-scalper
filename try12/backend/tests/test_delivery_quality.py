"""No broker, Windows time changes, production storage or live sockets."""
import asyncio
import sqlite3
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.market_data import feed_guard as fg, market_manager as mm
from app.services.market_data.clock_health import ClockHealth, parse_status
from app.services.market_data.delivery_audit import DeliveryAudit, fresh_quote
from app.services.market_data.tick_publisher import TickPublisher
from scripts import intelligence
from tests.test_feed_recovery import BASE, TOKEN, tick, bar, broker, prepare
from tests.test_ohlc_gap_fill import ohlc_db


def clock_report(offset="0.023", leap=0, age=50):
    return (f"Leap Indicator: {leap}(state)\nStratum: 4 (NTP)\nPhase Offset: {offset}s\n"
            f"Last Sync Error: 0\nTime since Last Good Sync Time: {age}s")


def test_clock_status_and_quarantine_metrics():
    assert not parse_status(clock_report())["warning"]
    assert parse_status(clock_report("-0,136"))["offset_ms"] == -136
    assert parse_status(clock_report("-0,136"))["warning"]
    assert not parse_status(clock_report(leap=3))["synced"]
    assert parse_status(clock_report(age=901))["warning"]
    with pytest.raises(ValueError):
        parse_status("unknown")
    health = ClockHealth()
    for i in range(10):
        health.record(tick(-130))
    assert health.status()["future_warning"]
    health.record(tick(-1400))
    assert health.status()["over_1s"] == 1
    health.buckets[-1][0] -= 61
    assert health.status()["future_60s"] == 0


@pytest.fixture
def guard(monkeypatch):
    clock = SimpleNamespace(t=0, now=lambda tz: BASE)
    clock.monotonic = lambda: clock.t
    monkeypatch.setattr(fg, "datetime", clock)
    monkeypatch.setattr(fg, "time", clock)
    g = fg.FeedGuard()
    g.configure([(TOKEN, "NIFTY", "NSE"), ("26009", "BANKNIFTY", "NSE"),
                 ("77", "NIFTYFUT", "NFO")])
    assert not g.should_recycle()
    return g, clock


def test_silent_open_single_attempt(guard):
    g, clock = guard
    clock.t = 59
    assert not g.should_recycle() and g.stale
    clock.t = 60
    assert g.should_recycle()
    g.reset()
    clock.t = 70
    assert not g.should_recycle()
    clock.t = 2000
    assert not g.should_recycle()


@pytest.mark.parametrize("missing,seconds", [("26009", 21), ("77", 61)])
def test_one_stream_cannot_mask_another(guard, missing, seconds):
    g, clock = guard
    clock.t = seconds
    for key in g.expected.keys() - {missing}:
        q = tick()
        q.token = key
        g.observe(q)
    assert g.should_recycle()
    assert list(g.outages) == [missing]
    g.reset()
    q = tick()
    q.token = missing
    g.observe(q)
    assert g.status()["outages"][-1]["outcome"] == "restored"


def test_future_stream_is_not_repaired_by_reconnecting(guard):
    g, clock = guard
    clock.t = 100
    for key in g.expected:
        q = tick(-100)
        q.token = key
        g.observe(q)
    assert not g.should_recycle() and g.stale


@pytest.mark.asyncio
async def test_selective_resend_and_cooldown():
    audit = DeliveryAudit()
    feed = SimpleNamespace(send_subscribe=AsyncMock(), guard=SimpleNamespace(stale=False))
    values = {"B": None}
    cache = SimpleNamespace(get_multiple_ticks=AsyncMock(return_value=values))
    for seconds in [0, 29, 31, 40]:
        at = BASE + timedelta(seconds=seconds)
        # Wide but fresh is not a missing subscription.
        values["A"] = dict(ts=at.isoformat(), best_bid=10, best_ask=100)
        await audit.check_quotes({"A", "B"}, cache, feed, at)
    feed.send_subscribe.assert_awaited_once_with("NFO", ["B"])
    assert not fresh_quote(dict(ts=at.isoformat(), best_bid=9, best_ask=8), at)
    assert not fresh_quote(values["A"], at + timedelta(seconds=100))
    values["B"] = values["A"]
    await audit.check_quotes({"A", "B"}, cache, feed, at)
    assert not audit.failed_since
    for seconds in [50, 90]:
        await audit.check_quotes(set(map(str, range(168))), cache, feed, BASE + timedelta(seconds=seconds))
    assert audit.quotes["suppressed"] and feed.send_subscribe.await_count == 1


@pytest.mark.asyncio
async def test_option_gap_only_between_persisted_bars(ohlc_db, monkeypatch):
    token, symbol = "99", "NIFTY29DEC2624000CE"
    live = [dict(bar(i), token=token, symbol=symbol) for i in (7, 9)]
    assert await mm.fill_ohlc_gaps(live, "NFO") == 2
    get = AsyncMock(return_value=[broker(8)[:-1] + [3]])
    monkeypatch.setattr(mm.angel_client, "get_candle_data", get)
    monkeypatch.setattr(mm.redis_cache, "get_candles", AsyncMock(return_value=live))

    async def merge(key, rows):
        live.extend(rows)

    monkeypatch.setattr(mm.redis_cache, "merge_history", merge)
    at = BASE + timedelta(minutes=13)
    kwargs = dict(exchange="NFO", lot_size=65, option=True)
    assert await mm.recover_session_minutes(token, symbol, at, **kwargs) == 1
    assert get.await_args.kwargs["from_date"] == get.await_args.kwargs["to_date"]
    assert get.await_args.kwargs["option_repair"] is True
    assert live[-1]["volume"] == 195
    assert await mm.recover_session_minutes(token, symbol, at, **kwargs) == 0
    get.assert_awaited_once()
    with pytest.raises(ValueError):
        await mm.recover_session_minutes(token, "NIFTYFUT", at, **kwargs)


def test_interrupted_boundaries_are_compared_without_replacement(ohlc_db, monkeypatch):
    live, _ = prepare(monkeypatch, [broker(i) for i in range(19)])
    audit, status = DeliveryAudit(), {}
    audit.observe(TOKEN, BASE, BASE + timedelta(minutes=18))
    n = asyncio.run(mm.recover_session_minutes(TOKEN, "NIFTY", BASE + timedelta(minutes=22),
                                               audit=audit.suspect[TOKEN], status=status))
    assert n == 17 and status["compared"] == 2 and len(status["discrepancies"]) == 2
    assert live[0]["close"] == live[1]["close"] == 111
    assert not audit.suspect[TOKEN]
    db = asyncio.run(mm._read_session_rows(TOKEN, BASE, BASE + timedelta(minutes=22)))
    assert db[BASE]["close"] == 111 and db[BASE + timedelta(minutes=18)]["close"] == 111


@pytest.mark.asyncio
async def test_overload_evidence_survives_success():
    pub = TickPublisher(SimpleNamespace(publish_batch=AsyncMock()), capacity=2)
    for i in range(4):
        pub.submit(i)
    pub.start()
    await pub.stop()
    state = pub.status()
    assert state["pressure"] and state["overflow"] == 2 and state["overload_events"] == 1
    assert state["peak_pending"] == 2 and state["batches"] == 1


def test_outage_intervals_and_validation_reasons():
    db = sqlite3.connect(":memory:")
    db.execute("create table quotes(at integer, valid integer)")
    at = int(BASE.timestamp())
    db.executemany("insert into quotes values(?,?)", [(at, 1), (at + 180, 0), (at + 240, 1)])
    rows = intelligence.quote_outages(db, at, at + 300)
    db.close()
    assert [(r["reason"], r["minutes"]) for r in rows] == [("no_capture", 2), ("no_valid_quotes", 1)]
    reasons = intelligence.validation_reasons({}, [], {"09:15": ["late"]},
                                               {"complete_minutes": 340, "trade_gaps": []})
    assert "09:15 check failed" in reasons and "09:20 check missing" in reasons
    assert "Fewer than 350 complete quote minutes" in reasons


@pytest.mark.asyncio
async def test_broad_options_outage_eventually_retries_without_storm():
    audit = DeliveryAudit()
    feed = SimpleNamespace(send_subscribe=AsyncMock(), guard=SimpleNamespace(stale=False))
    cache = SimpleNamespace(get_multiple_ticks=AsyncMock(return_value={}))
    tokens = {str(i) for i in range(168)}
    for sec in (0, 20, 90, 100):
        await audit.check_quotes(tokens, cache, feed, BASE + timedelta(seconds=sec))
    batches = [set(call.args[1]) for call in feed.send_subscribe.await_args_list]
    assert len(batches) == 2 and len(batches[0] | batches[1]) == 50
    feed.guard.stale = True
    await audit.check_quotes(tokens, cache, feed, BASE + timedelta(seconds=110))
    assert feed.send_subscribe.await_count == 2


@pytest.mark.asyncio
async def test_read_clock_after_snapshot(monkeypatch):
    from app.services.market_data import delivery_audit
    times = iter([BASE, BASE + timedelta(seconds=2)])
    monkeypatch.setattr(delivery_audit, "datetime", SimpleNamespace(now=lambda tz: next(times)))
    cache = SimpleNamespace(get_multiple_ticks=AsyncMock(return_value={
        "x": dict(ts=(BASE + timedelta(seconds=1)).isoformat(), best_bid=1, best_ask=2)}))
    audit = DeliveryAudit()
    await audit.check_quotes({"x"}, cache, SimpleNamespace(guard=SimpleNamespace(stale=False)))
    assert audit.quotes["fresh"] == 1


@pytest.mark.asyncio
async def test_thin_option_does_not_invent_or_overwrite(ohlc_db, monkeypatch):
    token, symbol = "99", "NIFTY29DEC2624000PE"
    live = [dict(bar(i), token=token, symbol=symbol) for i in (3, 6)]
    assert await mm.fill_ohlc_gaps(live, "NFO") == 2
    monkeypatch.setattr(mm.angel_client, "get_candle_data",
                        AsyncMock(return_value=[broker(i) for i in (3, 5, 6)]))
    monkeypatch.setattr(mm.redis_cache, "get_candles", AsyncMock(return_value=live))

    async def merge(key, rows):
        live.extend(rows)

    monkeypatch.setattr(mm.redis_cache, "merge_history", merge)
    manager = mm.MarketManager()
    monkeypatch.setattr(manager, "_lot_size", AsyncMock(return_value=65))
    status = {}
    await manager._repair_one(token, symbol, "NFO", BASE + timedelta(minutes=10), status, True)
    assert status["missing"] == status["recovered"] == 1
    assert status["compared"] == 2
    assert len(status["discrepancies"]) == 2
    assert [v["close"] for v in live] == [111, 111, 100]
    rows = await mm._read_session_rows(token, BASE, BASE + timedelta(minutes=20))
    assert BASE + timedelta(minutes=4) not in rows


@pytest.mark.asyncio
async def test_receipt_backlog_also_checks_boundaries(ohlc_db, monkeypatch):
    live = [bar(0), bar(3)]
    assert await mm.fill_ohlc_gaps(live, "NSE") == 2
    monkeypatch.setattr(mm.angel_client, "get_candle_data",
                        AsyncMock(return_value=[broker(i) for i in range(4)]))
    monkeypatch.setattr(mm.redis_cache, "get_candles", AsyncMock(return_value=live))

    async def merge(key, rows):
        live.extend(rows)

    monkeypatch.setattr(mm.redis_cache, "merge_history", merge)
    manager = mm.MarketManager()
    status = {}
    await manager._repair_one(TOKEN, "NIFTY", "NSE", BASE + timedelta(minutes=8), status)
    assert status["compared"] == status["recovered"] == 2 and not status["missing"]
    assert len(status["discrepancies"]) == 2
    assert [v["close"] for v in live[:2]] == [111, 111]


def test_instrumentation_does_not_approve_failed_slot():
    checks = {slot: [] for slot in intelligence.SLOTS}
    books = {k: {"evaluated": 5, "metrics": {"open": 0}} for k in intelligence.BOOKS}
    coverage = dict(complete_minutes=352, trade_gaps=[])
    assert not intelligence.validation_reasons(books, [], checks, coverage)
    checks["09:15"] = ["missing quotes"]
    assert intelligence.validation_reasons(books, [], checks, coverage) == ["09:15 check failed"]
