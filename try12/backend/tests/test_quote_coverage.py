import json
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from scripts import observer
from tests.test_intelligence import AT, ITEM, c, parts, quote, run, sample


def summary(**values):
    tick = dict(quote(AT), **values)
    return c.capture_summary([sample(AT, ITEM, tick, 25000)], AT)


def test_wide_quote_is_fresh_but_never_eligible(monkeypatch):
    monkeypatch.setattr(c, "EXPECTED_CONTRACTS", 1)
    cap = summary(best_bid=.50, best_ask=.55, ltp=.50)
    assert cap["fresh"] == 1 and cap["wide_tokens"] == ["123"]
    assert cap["tokens"] == [] and cap["valid"] == 0
    assert c.coverage({"sent_nfo": ["123"]}, cap)["unpriced"] == []
    assert c.coverage({"sent_nfo": []}, cap)["missing"] == ["123"]
    book = dict(positions=[dict(open=True, token="123")], guards=[], cycle=AT.isoformat())
    issues = c.health(parts(AT), {"Original": book}, cap, AT)
    assert not any("coverage" in i for i in issues)
    assert any("open contract" in i for i in issues)


@pytest.mark.parametrize("change", [
    {"best_bid": 0}, {"best_ask": None}, {"best_bid": 101},
    {"ts": None}, {"ts": (AT + timedelta(seconds=1)).isoformat()},
    {"exchange_ts": (AT.timestamp() - 61) * 1000},
    {"ts": (AT - timedelta(seconds=61)).isoformat()},
])
def test_invalid_pair_still_alerts(change):
    cap = summary(**change)
    assert not cap["fresh"] and not cap["valid"]
    assert c.coverage({"sent_nfo": ["123"]}, cap)["unpriced"] == ["123"]
    assert any("Incomplete fresh" in i for i in c.health(parts(AT), {}, cap, AT))


def test_last_price_and_valid_quote():
    assert summary()["tokens"] == ["123"]
    cap = summary(ltp=0)
    assert cap["fresh"] == 1 and cap["invalid_ltp"] == ["123"]
    assert not cap["valid"] and not cap["wide_tokens"]
    assert any("last price" in i for i in c.health(parts(AT), {}, cap, AT))


def test_quote_during_lookup(monkeypatch):
    @asynccontextmanager
    async def primary():
        yield None

    cache = SimpleNamespace(lrange=AsyncMock(return_value=[]), get=AsyncMock(return_value="25000"),
                            mget=AsyncMock(return_value=[json.dumps(quote(AT + timedelta(seconds=1)))]))
    item = SimpleNamespace(token="123", expiry=ITEM[2], strike=25000, option_type="CE", lot_size=65)
    monkeypatch.setattr(observer, "primary", primary)
    monkeypatch.setattr(observer, "universe", AsyncMock(return_value=[item]))
    monkeypatch.setattr(observer, "datetime", SimpleNamespace(now=lambda zone: AT + timedelta(seconds=2)))
    result = run(observer.chain(cache, AT))
    assert all(x["quotes"]["stale"] == 0 for x in result.values())
