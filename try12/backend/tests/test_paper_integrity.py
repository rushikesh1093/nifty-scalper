"""Isolated Dec 24 examples. Constructed ticks and quotes are not archived evidence."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.research.study_session import execution
from app.runtime.context import using
from app.services.market_data import feed_guard as fg
from app.services.market_data.chart_integrity import audit, inspect_page
from app.services.market_data.study_collector import study_iv, closing_metrics, fresh_price
from app.services.market_data.timestamps import IST
from app.services.trading import decision_evidence as journal
from app.services.trading.paper_engine import paper_engine
from tests.helpers import fake_candidate, make_signal, run, stub_select
from tests.test_risk_gate import day
from tests.test_study_session import position

NOW = datetime(2026, 12, 24, 12, 40, 2, tzinfo=IST)
EXP = NOW.date() + timedelta(days=5)


def test_evidence_stamp_uses_bound_clock():
    fixed = NOW.astimezone(timezone.utc)
    with using(Row(clock=Row(now_utc=lambda: fixed))):
        assert journal.stamp() == fixed.isoformat()


@pytest.mark.parametrize("side", ["CE", "PE"])
def test_percent_iv_without_wire_iv(side):
    inst = Row(token="7", strike=25300, option_type=side, expiry=EXP)
    tick = dict(token="7", ts=NOW.isoformat(), exchange_ts=int(NOW.timestamp()*1000),
                ltp=180, best_bid=160, best_ask=162)
    iv = study_iv(inst, tick, 25300, EXP, NOW)
    assert 5 < iv < 30
    assert iv == study_iv(inst, dict(tick, ltp=200), 25300, EXP, NOW)
    assert study_iv(inst, tick, None, EXP, NOW) is None
    assert study_iv(inst, tick, 25300, NOW.date(), NOW) is None
    for change in (dict(token="8"), dict(ts=None), dict(best_bid=163),
                   dict(exchange_ts=tick["exchange_ts"]+100),
                   dict(ts=(NOW-timedelta(seconds=121)).isoformat())):
        assert study_iv(inst, dict(tick, **change), 25300, EXP, NOW) is None
    assert fresh_price(tick, "7", NOW + timedelta(seconds=121)) is None


def test_close_metrics_no_substitution():
    feat = Row(snapshot_time=NOW.replace(hour=15, minute=26), atm_strike=25300,
               atm_ce_iv=16, atm_pe_iv=14, vix_snapshot=13)
    assert closing_metrics(feat, NOW.date(), 25300) == dict(atm_iv=15, india_vix=13)
    assert closing_metrics(feat, NOW.date(), 25350) == dict(india_vix=13)
    feat.atm_pe_iv = None
    assert closing_metrics(feat, NOW.date(), 25300) == dict(india_vix=13)
    feat.snapshot_time = NOW
    assert not closing_metrics(feat, NOW.date(), 25300)


def test_dec24_reconciliation():
    p = position()
    assert execution(p)["reconciled"] is None
    vars(p).update(actual_entry=100.20, actual_exit=89.80, quantity=50,
                   gross_pnl=-520.00, brokerage=40, statutory_charges=10.00)
    assert execution(p)["reconciled"] and execution(p)["computed_net"] == -570.00
    p.net_pnl += 1
    assert execution(p)["reconciled"] is False
    p.brokerage = None
    assert execution(p)["reconciled"] is None


def test_partial_exit():
    p = position()
    vars(p).update(actual_entry=100, actual_exit=80, quantity=50, original_quantity=100,
                   partial_exit_price=130, partial_exit_qty=50, brokerage=60,
                   statutory_charges=20, net_pnl=420, gross_pnl=500)
    assert execution(p)["reconciled"]
    p.original_quantity = 50
    assert execution(p)["reconciled"] is None


def bars():
    start = NOW.replace(hour=9, minute=15, second=0)
    return [json.dumps(dict(token="7", symbol="OPT", interval="ONE_MINUTE",
                            timestamp=(start+timedelta(minutes=i)).isoformat(),
                            open=2, high=3, low=1, close=2, volume=1)) for i in range(375)]


def test_per_key_integrity():
    rows = bars()
    def check(raw, ttl=80):
        return audit("7", "OPT", EXP, NOW.replace(hour=15, minute=29, second=0), raw, ttl)
    assert check(rows)["state"] == "complete"
    assert check(rows, -1)["state"] == "invalid_ttl"
    assert check([])["state"] == "empty"
    assert check(rows[:-1])["state"] == "stale"
    assert check(rows + rows[-1:])["state"] == "partial"
    for change in [dict(symbol="OLD"), dict(token="99"), dict(quality=dict(incomplete=True)),
                   dict(interval="FIVE_MINUTE"), dict(low=4)]:
        raw = rows.copy()
        raw[185] = json.dumps(dict(json.loads(raw[185]), **change))
        assert check(raw)["missing_minutes"] == ["12:20"]
    assert check(rows[:185]+["junk"]+rows[186:])["issues"] == {"malformed": 1}


async def test_paginated_redis_failure():
    manager = Row(_watch_symbols={"6": "OTHER", "7": "OPT"}, _watch_expiry={"7": EXP},
                  _broker_closes={})
    cache = MagicMock()
    pipe = cache._r().pipeline.return_value.__aenter__.return_value
    pipe.lrange, pipe.ttl = MagicMock(), MagicMock()
    pipe.execute = AsyncMock(side_effect=[(bars(), 60), TimeoutError()])
    for expected in ("complete", "unavailable"):
        page = await inspect_page(manager, cache, 1, 1, NOW.replace(hour=15, minute=31))
        assert page["page_counts"] == {expected: 1} and page["total"] == 2
    pipe.ttl.assert_called_with("ohlc:7:ONE_MINUTE")


def test_single_silent_anchor(monkeypatch):
    monkeypatch.setattr(fg, "datetime", Row(now=lambda tz: NOW))
    monkeypatch.setattr(fg, "time", Row(monotonic=lambda: 100))
    guard = fg.FeedGuard()
    guard.configure([("1", "NIFTY", "NSE"), ("2", "BANKNIFTY", "NSE")])
    guard.should_recycle()
    guard.good = {"1": 88, "2": 99}
    guard.last_valid["1"] = NOW - timedelta(seconds=12)
    assert not guard.should_recycle() and guard.stale
    assert guard.renewal() == ("NSE", "1")
    assert guard.renewal() is None and guard.stale
    guard.observe(Row(token="1", received_at=NOW, exchange_ts=int(NOW.timestamp()*1000), ltp=25300))
    assert not guard.stale and guard.recent[-1]["seconds"] == 12


@pytest.mark.parametrize("book,blocked", [("original", False), ("improved", True), ("shadow", True)])
def test_signal_evidence(day, sqlite_db, monkeypatch, tmp_path, book, blocked):
    monkeypatch.setattr(journal, "ROOT", tmp_path)
    stub_select(monkeypatch, fake_candidate(ltp=40, lot_size=65))
    probe = AsyncMock(return_value="delivery_stale" if blocked else None)
    rc = replace(day, evidence_account=book, is_replay=False, entry_health=probe)
    async def exercise():
        signal = make_signal()
        bar = dict(close=25302.60, quality=dict(last_exchange_ms=123))
        async with journal.scope(Row(evaluate=make_signal), NOW, [bar], [bar],
                                 {"rsi": 45}, {"volume": 5}, "sample"):
            journal.emitted(signal)
            bar["close"] = 30000
            assert await paper_engine.handle_signal(signal) is (not blocked)
    with using(rc):
        run(exercise())
    path = tmp_path / (book + ".sqlite3")
    assert path.exists()
    with closing(sqlite3.connect(path)) as db:
        body, digest = db.execute("SELECT payload, sha256 FROM decisions").fetchone()
        assert hashlib.sha256(body.encode()).hexdigest() == digest
        record = json.loads(body)
        assert record["candles"][0]["close"] == 25302.60
        assert record["account"] == book and record["decision_at"] and record["signal_id"]
        assert record["outcome"] == ("skipped" if blocked else "opened")
        assert bool(record["position_id"]) != blocked
        assert record["health_checks"][0]["reason"] == probe.return_value
        for sql in ("DELETE FROM decisions", "UPDATE decisions SET payload='x'",
                    "INSERT OR REPLACE INTO decisions SELECT * FROM decisions"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(sql)
    with using(replace(rc, is_replay=True)):
        async def replay():
            async with journal.scope(None, NOW, [], [], {}, {}, None):
                assert journal._current.get() is None
        run(replay())


@pytest.mark.parametrize("name,spot", [("NIFTY", 25300), ("BANKNIFTY", 55000)])
async def test_snapshot_no_wire_iv(monkeypatch, name, spot):
    from app.services.market_data import study_collector as sc
    from app.services.broker import instrument_sync
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)
    monkeypatch.setattr(sc, "datetime", Clock)
    monkeypatch.setattr(sc, "trading_day", NOW.date)
    monkeypatch.setattr(instrument_sync, "get_active_expiries", AsyncMock(return_value=[EXP]))
    db = MagicMock()
    db.commit = AsyncMock()
    db.execute = AsyncMock(side_effect=[
        MagicMock(scalar_one_or_none=MagicMock(return_value=Row(
            token=side, option_type=side, strike=spot, expiry=EXP))) for side in ("CE", "PE")])
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = db
    monkeypatch.setattr(sc, "AsyncSessionLocal", factory)
    async def tick(token):
        price = {"CE": 180, "PE": 181, sc.VIX_TOKEN: 14}.get(token, spot)
        return dict(token=token, ts=NOW.isoformat(), exchange_ts=int(NOW.timestamp()*1000),
                    ltp=price, best_bid=None, best_ask=None, volume=None, oi=None)
    monkeypatch.setattr(sc.redis_cache, "get_tick", tick)
    monkeypatch.setattr(sc.redis_cache, "get_candles", AsyncMock(return_value=[]))
    collector = sc.StudyCollector()
    await collector._take_snapshot(name)
    db.commit.assert_awaited_once()
    feature = db.add.call_args.args[0]
    assert feature.atm_ce_iv > 0 and feature.atm_pe_iv > 0
    assert feature.vix_snapshot == 14
    assert collector.iv_status[name]["state"] == "complete"


async def test_renewal_uses_desired_subscription_only(monkeypatch):
    from app.services.market_data import feed
    ws = Row(send=AsyncMock())
    client = feed.MarketFeed()
    client._ws = ws
    client.subscribe("NSE", ["26000"])
    monkeypatch.setattr(feed, "_ws_is_open", lambda s: s is ws)
    await client._send_change("NSE", ["26000", "unknown"], True)
    message = json.loads(ws.send.await_args.args[0])
    assert message["action"] == 1
    assert message["params"]["tokenList"][0]["tokens"] == ["26000"]


def test_aggregator_refusal_and_journal_failure(day, monkeypatch, tmp_path, caplog):
    from app.strategies import base
    monkeypatch.setattr(journal, "ROOT", tmp_path)
    monkeypatch.setattr(base.signal_aggregator, "should_act", lambda signal: (False, "test", "blocked"))
    monkeypatch.setattr(base.no_trade, "record_signal_gate", AsyncMock())
    async def exercise():
        async with journal.scope(Row(evaluate=make_signal), NOW, [], [], {}, {}, None):
            assert not await base.SignalBus.publish(make_signal())
    with using(replace(day, evidence_account="original")):
        run(exercise())
        with closing(sqlite3.connect(tmp_path / "original.sqlite3")) as db:
            row = json.loads(db.execute("SELECT payload FROM decisions").fetchone()[0])
            assert row["reason"] == "blocked" and row["decision_at"]
            assert row["signal_id"] is None and row["entry_quote"] is None
        monkeypatch.setattr(journal, "append", MagicMock(side_effect=OSError("full")))
        run(exercise())
        assert "Lost paper decision evidence" in caplog.text


async def test_seed_reads_back_partial_cache(monkeypatch):
    from app.services.market_data import market_manager as mm
    cache = MagicMock()
    cache.merge_option_history = AsyncMock()
    pipe = cache._r().pipeline.return_value.__aenter__.return_value
    pipe.lrange, pipe.ttl = MagicMock(), MagicMock()
    pipe.execute = AsyncMock(return_value=(bars()[1:], 3600))
    broker = AsyncMock(return_value=[["2026-12-24T09:15:00+05:30", 2, 3, 1, 2, 10]])
    monkeypatch.setattr(mm.angel_client, "get_candle_data", broker)
    monkeypatch.setattr(mm, "redis_cache", cache)
    monkeypatch.setattr(mm, "history_budget", Row(until=0, paused=False, clock=lambda: 10))
    monkeypatch.setattr(mm, "_chart_end", lambda now, closes: NOW.replace(hour=15, minute=29, second=0))
    manager = mm.MarketManager()
    manager._watch_expiry["7"] = EXP
    async def identity(token, exchange, candles):
        return candles
    monkeypatch.setattr(manager, "_rest_candles_to_feed_units", identity)
    await manager._seed_historical_ohlc([("7", "OPT")])
    broker.assert_awaited_once()
    cache.merge_option_history.assert_awaited_once()
    assert manager.chart_seed["loaded"] == 1
    assert manager.chart_seed["verified_at_seed"] == {"partial": 1}
