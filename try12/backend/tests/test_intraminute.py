"""Synthetic receipt streams around the recorded December 24 interruption."""
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app.services.market_data import tick_writer as tw
from app.services.market_data.candle_quality import MinuteScan, afternoon_gaps
from app.services.market_data.timestamps import IST
from app.strategies.indicators import resample
from app.strategies.replacements import AfternoonContinuation
from scripts import intelligence as intel

OPEN = datetime(2026, 12, 24, 9, 15, tzinfo=IST)
BASE = OPEN.replace(hour=12, minute=20)
LEFT = BASE + timedelta(seconds=46, microseconds=567427)
RIGHT = BASE + timedelta(minutes=1, seconds=17, microseconds=499599)
SOURCE = BASE.replace(minute=39)
TOKEN = intel.SPOTS["NIFTY"]


def tick(at, price=25320., token=TOKEN):
    return tw.TickData(token, "NSE", price, received_at=at, exchange_ts=int(at.timestamp()) * 1000)


def session():
    # Keep the observed gap and setup extrema. Other ticks are synthetic.
    for i in range(205):
        minute = OPEN + timedelta(minutes=i)
        for sec in range(0, 60, 5):
            instant = minute + timedelta(seconds=sec)
            if LEFT < instant < RIGHT:
                continue
            price = 25320.
            if i == 0:
                price = 25496.1 if sec == 0 else 25285.25
            if i == 170:
                price = 25343.3
            if i == 190:
                price = 25307.5
            if i == 200 and sec == 0:
                price = 25317.05
            if i == 204 and sec == 55:
                price = 25302.6
            yield tick(instant, price)
            if instant == BASE + timedelta(seconds=45):
                yield tick(LEFT, 25320.95)
                yield tick(RIGHT, 25321.4)
    yield tick(SOURCE + timedelta(minutes=1), 25302.)


def test_dec24_complete_minute_grid_and_1240_setup():
    writer = tw.TickWriter()
    scan = MinuteScan()
    candles = []
    for q in session():
        scan.add(q.received_at, q.exchange_ts, q.ltp, q.volume)
        candle = writer._candle_builder.update(q)
        if candle:
            candles.append(candle)
            writer._record_quality(candle)
    assert len(candles) == 205
    stats = scan.finish()
    assert all(c["quality"] == stats[c["bucket_start"]] for c in candles)
    gaps = writer.diagnostics()["spot_gaps"]
    assert [g["minute"][11:16] for g in gaps] == ["12:20", "12:21"]
    assert [g["overlap_s"] for g in gaps] == [13.432573, 17.499599]
    assert all(g["max_gap_s"] == 30.932172 and g["gap_count"] == 1 for g in gaps)
    bars = resample(candles, 5)
    assert len(bars) == 41 and bars[-1]["end"].strftime("%H:%M") == "12:40"
    assert bars[-4]["quality"]["affected_minutes"] == [g["minute"] for g in gaps]
    assert "quality" not in bars[-1]
    assert AfternoonContinuation().setup(bars, {}) == (-1, 25343.3)
    assert bars[-1]["close"] == 25302.6

    # Simulate cleared live state after restart. The archived flags must survive.
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(intel.DDL)
        evidence = intel.diagnostics({"writer": writer.diagnostics()})
        for i in range(2):
            intel.capture_integrity(db, SOURCE + timedelta(seconds=i), evidence)
        summary = intel.integrity_summary(db, SOURCE, {})
    assert summary["spot_gaps"] == gaps
    assert summary["first_faults"]["Intraminute spot delivery gap"] == LEFT.isoformat()
    trade = dict(id="current-P29", strategy="AFTERNOON_CONTINUATION",
                 sizing={"source_minute": SOURCE.isoformat()})
    report = {"Original": {"trades": [trade]}}
    result = intel.affected_setups(report, summary["spot_gaps"])
    assert result[0]["trade"] == "current-P29"
    assert [x["window"] for x in result[0]["gaps"]] == ["consolidation"] * 2
    assert not intel.affected_setups(report, [dict(g, token="other") for g in gaps])
    json.dumps(summary, allow_nan=False)


@pytest.mark.parametrize("seconds,flag", [(9.999, False), (10., True), (11., True)])
def test_same_minute_threshold_and_rejected_tick(seconds, flag):
    builder = tw.CandleBuilder()
    builder.update(tick(BASE))
    rejected = tick(BASE + timedelta(seconds=5), 99999)
    rejected.exchange_ts += 1
    builder.update(rejected)
    builder.update(tick(BASE + timedelta(seconds=6), token="other"))
    for n in range(10):
        builder.update(tick(BASE + timedelta(seconds=seconds + 5*n)))
    bar = builder.update(tick(BASE + timedelta(minutes=1)))
    assert builder.rejected == 1 and bar["high"] == 25320.
    assert bar["quality"]["incomplete"] is flag
    assert bar["quality"]["accepted_ticks"] == 11
    assert bar["quality"]["max_gap_s"] == seconds


def test_session_boundary_and_exact_window_edges():
    scan = MinuteScan()
    for start in [OPEN - timedelta(days=1), OPEN]:
        for sec in range(0, 60, 5):
            scan.add(start + timedelta(seconds=sec), 0, 100, 0)
    assert all(not q["incomplete"] for q in scan.finish().values())
    end = SOURCE + timedelta(minutes=1)
    times = [OPEN, OPEN + timedelta(minutes=135), end - timedelta(minutes=36),
             end - timedelta(minutes=35), end - timedelta(minutes=5), end]
    assert [x["window"] for x in afternoon_gaps(SOURCE, times)] == [
        "morning_range", "consolidation", "breakout"]


def test_dec24_archive_remembers_spot_gap_after_restart():
    scan = MinuteScan()
    for q in session():
        scan.add(q.received_at, q.exchange_ts, q.ltp, q.volume)
    gaps = [dict(token=TOKEN, minute=t.astimezone(IST).isoformat(), **row)
            for t, row in scan.finish().items() if t <= SOURCE and row["incomplete"]]
    trade = dict(id="current-P29", strategy="AFTERNOON_CONTINUATION", token="63828",
                 entry="2026-12-24T12:40:02.153685+05:30", exit="2026-12-24T12:46:13.573468+05:30",
                 open=False, qty=65, net=-1182.62, entry_source="ASK", exit_source="LTP_GAP",
                 sizing={"source_minute": SOURCE.isoformat()})
    data = {"Original": dict(trades=[trade], skipped=[], gates=[], evaluated=1, signal_times=[])}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(intel.DDL)
        intel.capture_integrity(db, SOURCE, {"spot_gaps": gaps})
        intel.archive(db, OPEN.replace(hour=15, minute=36), data, [], {}, {})
        report = json.loads(db.execute("SELECT body FROM reports").fetchone()[0])
    assert not report["eligible"]
    assert "Intraminute spot delivery gap" in report["validation_reasons"]
    assert report["integrity"]["affected_setups"][0]["trade"] == "current-P29"
    assert report["books"]["Original"]["metrics"]["net"] == -1182.62


def test_partial_edges_and_multiple_gaps():
    scan = MinuteScan()
    for seconds in (11, 23, 28, 33, 38, 43):
        scan.add(BASE + timedelta(seconds=seconds), 0, 100, 0)
    evidence = scan.finish()[BASE]
    assert evidence["gap_count"] == 3
    assert evidence["max_gap_s"] == 17 and evidence["overlap_s"] == 17


async def test_writer_flags_only_after_commit(monkeypatch):
    writer = tw.TickWriter()
    db = AsyncMock()
    db.__aenter__.return_value = db
    monkeypatch.setattr(tw, "AsyncSessionLocal", lambda: db)
    push = AsyncMock()
    monkeypatch.setattr(tw.redis_cache, "push_candle", push)
    await writer._flush_buffer([tick(BASE), tick(LEFT)])
    await writer._flush_buffer([tick(RIGHT)])
    assert push.await_args.args[2]["quality"]["incomplete"]
    assert len(writer.diagnostics()["spot_gaps"]) == 1
    current = writer._candle_builder._candles[TOKEN]["_quality"]
    db.commit.side_effect = OSError("uncertain")
    with pytest.raises(OSError):
        await writer._flush_buffer([tick(RIGHT + timedelta(seconds=11)),
                                    tick(BASE + timedelta(minutes=2))])
    assert current.count == 1 and current.last == RIGHT.astimezone(timezone.utc)
    assert push.await_count == 1 and len(writer.diagnostics()["spot_gaps"]) == 1
