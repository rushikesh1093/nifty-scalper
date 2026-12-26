"""Isolated regression coverage. No broker or account credentials."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.market_data.delivery_audit import DeliveryAudit, blocks_live_feed, STALE_SECONDS
from app.services.market_data.tick_writer import batch_delay, FLUSH_INTERVAL
from app.services.trading import paper_engine as engine
from app.services.trading.mode_manager import mode_manager
from scripts import intelligence as intel
from tests.test_intelligence import AT, ITEM, row, quote


@pytest.mark.parametrize("changes,blocked", [
    ({}, False), ({"missing": 1}, True), ({"comparison_only": False}, True),
    ({"http_status": 401}, True), ({"http_status": 503}, False),
    ({"http_status": None}, True),
    ({"error": "ValueError"}, True), ({"missing": None}, True),
])
def test_live_health(changes, blocked):
    record = dict(error="HTTPStatusError", http_status=429, comparison_only=True, missing=0)
    record.update(changes)
    assert bool(blocks_live_feed({"index": record})) is blocked


async def test_vix_subscription_refresh_never_fabricates_price():
    audit = DeliveryAudit()
    cache = SimpleNamespace(get_tick=AsyncMock(return_value={"ltp": 14, "ts": AT.isoformat()}))
    feed = SimpleNamespace(guard=SimpleNamespace(stale=False), send_subscribe=AsyncMock())
    await audit.check_vix("26017", cache, feed, AT)
    feed.send_subscribe.assert_not_awaited()
    await audit.check_vix("26017", cache, feed, AT + timedelta(seconds=STALE_SECONDS-10))
    feed.send_subscribe.assert_awaited_once_with("NSE", ["26017"])
    await audit.check_vix("26017", cache, feed, AT + timedelta(seconds=STALE_SECONDS+1))
    assert not audit.vix["fresh"] and feed.send_subscribe.await_count == 1
    feed.guard.stale = True
    await audit.check_vix("26017", cache, feed, AT + timedelta(minutes=3))
    assert feed.send_subscribe.await_count == 1


async def test_renew_option_before_expiration():
    audit = DeliveryAudit()
    cache = SimpleNamespace(get_multiple_ticks=AsyncMock(return_value={"123": quote(AT)}))
    feed = SimpleNamespace(guard=SimpleNamespace(stale=False), send_subscribe=AsyncMock())
    await audit.check_quotes(["123"], cache, feed, AT + timedelta(seconds=STALE_SECONDS-5))
    assert audit.quotes["fresh"] == 1
    feed.send_subscribe.assert_awaited_once_with("NFO", ["123"])


@pytest.mark.parametrize("delay", [1, 60, None])
async def test_snapshot_retry(monkeypatch, delay):
    first = [row(AT, age=100)]
    second = [row(AT + timedelta(seconds=delay))] if delay else TimeoutError()
    monkeypatch.setattr(intel, "capture", AsyncMock(side_effect=[first, second]))
    result = await intel.capture_with_retry(None, [ITEM], AT)
    assert result == (second if delay == 1 else first)


def test_stop_validation():
    tick = dict(quote(AT, 67.7), best_ask=67.85, best_bid_qty=195, ltp=67.6, quantity=65, age_s=0)
    pricing = dict(trigger=67.9, reason="SL", source="LTP_GAP", quote_slippage_pct=0.05,
                   stale_tick_seconds=60, quote_max_spread_pct=5)
    trade = dict(sizing={"exit_quote": tick, "exit_pricing": pricing}, qty=65, exit=AT,
                 exit_source="LTP_GAP", reason="SL", sell=67.6)
    assert intel.verified_stop_quote(trade)
    assert not intel.verified_stop_quote(dict(trade, sell=67.7))
    assert not intel.verified_stop_quote(dict(trade, sizing={"exit_quote": tick}))
    for bad in (dict(age_s=100), dict(best_bid_qty=1), dict(best_bid=0),
                dict(ts=(AT + timedelta(seconds=1)).isoformat()), dict(ltp=68)):
        assert not intel.verified_stop_quote(dict(trade, sizing={
            "exit_quote": dict(tick, **bad), "exit_pricing": pricing}))


async def test_capital_refresh_only_current_paper_context(monkeypatch):
    rc = SimpleNamespace(run_id="replay", sessions=object())
    monkeypatch.setattr(engine, "ctx", lambda: rc)
    monkeypatch.setattr(engine, "params", lambda: SimpleNamespace(forward_trio=True))
    refresh = AsyncMock()
    monkeypatch.setattr(mode_manager, "reconcile_used_capital", refresh)
    await engine._refresh_display_capital()
    refresh.assert_not_awaited()
    rc.run_id = "PAPER"
    await engine._refresh_display_capital()
    refresh.assert_awaited_once_with(session_factory=rc.sessions)
    refresh.side_effect = RuntimeError()
    await engine._refresh_display_capital()


def test_boundary_flush_budget():
    assert batch_delay(SimpleNamespace(received_at=AT)) <= 0.1
    assert batch_delay(SimpleNamespace(received_at=AT.replace(second=20))) == FLUSH_INTERVAL


def test_reconciliation_with_realistic_gap_and_missing_evidence(tmp_path, monkeypatch):
    from contextlib import closing
    from scripts.intel_analysis import record

    root = tmp_path / "test-only"
    intel.prepare(root)
    monkeypatch.setattr(intel, "EXPECTED_CONTRACTS", 1)
    end = AT + timedelta(minutes=6)
    tick = dict(quote(end, 67.7), best_ask=67.85, best_bid_qty=195,
                ltp=67.60, quantity=65, age_s=0.6)
    pricing = dict(trigger=67.9, reason="SL", source="LTP_GAP", quote_slippage_pct=0.05,
                   stale_tick_seconds=60, quote_max_spread_pct=5)
    detail = {"exit_quote": tick, "exit_pricing": pricing,
              "entry_quote": dict(quote(AT), age_s=0)}
    trade = dict(id="T", token=ITEM[1], qty=65, entry=AT.isoformat(), entry_source="ASK",
                 exit=(end + timedelta(milliseconds=600)).isoformat(),
                 reason="SL", sell=67.6, exit_source="LTP_GAP", sizing=detail)
    books = {"Shadow": {"trades": [trade]}}
    with closing(intel.connect(root)) as db:
        record(db, [row(AT + timedelta(minutes=i)) for i in range(7)])
        assert intel.session_coverage(db, end, books)["trade_gaps"] == []
        tick["best_bid_qty"] = 10
        assert intel.session_coverage(db, end, books)["trade_gaps"] == [
            ["Shadow", "T", "exit quote unverified"]]
        tick["best_bid_qty"] = 195
        del detail["exit_pricing"]
        assert intel.session_coverage(db, end, books)["trade_gaps"]


async def test_wide_but_fresh_quote_not_retried(monkeypatch):
    wide = [row(AT, bid=0.5)]
    capture = AsyncMock(return_value=wide)
    monkeypatch.setattr(intel, "capture", capture)
    assert await intel.capture_with_retry(None, [ITEM], AT) == wide
    capture.assert_awaited_once()


async def test_no_retroactive_minute_repair_for_a_future_packet(monkeypatch):
    from tests.test_feed_recovery import tick
    from app.services.market_data import market_manager as mm
    from app.services.market_data.tick_writer import CandleBuilder

    manager = mm.MarketManager()
    packet = tick(-250)
    raw = AsyncMock()
    cache = AsyncMock()
    monkeypatch.setattr(mm.tick_writer, "push", raw)
    monkeypatch.setattr(mm.redis_cache, "set_snapshot", cache)
    await manager._on_tick(packet)
    raw.assert_awaited_once_with(packet)
    cache.assert_not_awaited()
    builder = CandleBuilder()
    assert builder.update(packet) is None
    assert builder.rejected == 1 and not builder._candles
