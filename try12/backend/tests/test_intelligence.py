import json
from contextlib import closing
from datetime import datetime, timedelta

import httpx
import pytest

from scripts import intelligence as c
from scripts.intel_analysis import compare, missed, record, sample, walk
from tests.helpers import run

AT = datetime(2026, 12, 21, 10, 0, tzinfo=c.IST)
ITEM = ("NIFTY", "123", "2026-12-29", 22600, "CE", 65)


async def test_saved_comparison_window(tmp_path):
    import sqlite3
    engines = []
    try:
        for i in range(2):
            path = tmp_path / f"book-{i}.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE comparison (id INTEGER PRIMARY KEY, since TEXT)")
                db.execute("INSERT INTO comparison VALUES(1,?)", ((AT + timedelta(hours=i)).isoformat(),))
                db.commit()
            engines.append(c.readonly(path))
        sources = {"trial": {}, "shadow": {}}
        assert await c.comparison_start(sources, engines) == (AT + timedelta(hours=1), ["trial", "shadow"])
        sources["trial"]["since"] = (AT + timedelta(hours=2)).isoformat()
        assert await c.comparison_start(sources, engines) == (AT + timedelta(hours=2), ["shadow"])
        sources["shadow"]["since"] = AT.isoformat()
        assert await c.comparison_start(sources, engines) == (AT + timedelta(hours=2), [])
    finally:
        for engine in engines:
            await engine.dispose()


async def test_missing_worker_returns_empty_status():
    for response in (httpx.Response(500, text="Internal Server Error"),
                     httpx.Response(200, text="Internal Server Error"), httpx.Response(200, json=[])):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client:
            assert await c.fetch(client, "trial") == {}


def quote(at, bid=100, age=0):
    return {
        "best_bid": bid,
        "best_ask": bid + 0.2,
        "ltp": bid + 0.1,
        "volume": 5000,
        "oi": 100000,
        "ts": (at - timedelta(seconds=age)).isoformat(),
        "best_bid_qty": 65,
        "best_ask_qty": 130,
    }


def row(at, bid=100, age=0):
    return sample(at, ITEM, quote(at, bid, age), 22600)


def signal():
    return {
        "id": "S",
        "at": AT.isoformat(),
        "status": "SKIPPED",
        "direction": "BUY",
        "strategy": "MOMENTUM_BURST",
        "spot": 22600,
        "reason": "limit",
        "trade": None,
        "code": "SIZED_TO_ZERO",
        "scores": [{"strike": 22600}],
        "expiry": "explicit expiry 2026-12-29",
    }


def ledger(now, entered=False):
    s = signal()
    t = {
        "id": "P1",
        "symbol": "ABC",
        "signal": "S",
        "token": "123",
        "entry_source": "ASK",
        "exit_source": "BID",
        "sizing": {
            "entry_quote": dict(quote(AT), age_s=2),
            "exit_quote": dict(quote(AT + timedelta(minutes=2)), age_s=0),
        },
        "qty": 65,
        "entry": (AT + timedelta(seconds=2)).isoformat(),
        "exit": (AT + timedelta(minutes=2)).isoformat(),
        "buy": 101,
        "sell": 105,
        "gross": 260,
        "net": 200,
        "brokerage": 40,
        "tax": 20,
        "open": False,
        "fallback": True,
        "retry": True,
    }
    if entered:
        s.update(status="SELECTED", trade=t, code=None)
    return {
        "positions": [t] if entered else [],
        "signals": [s],
        "cycle": now.isoformat(),
        "guards": [],
        "gates": [],
        "profile": {"capital": 80000},
        "evaluated": 60,
    }


def parts(now):
    return {
        "health": {
            "status": "ok",
            "feed_connected": True,
            "session_valid": True,
            "redis": "ok",
            "subscriptions": 173,
            "clock": {"state": "observed", "warning": False},
            "delivery": {"stale": False},
        },
        "monitor": {
            "updated": now.isoformat(),
            "runner": {"runner_running": True},
            "market": {"status": "OK"},
        },
        "trial": {"state": "Monitoring", "updated": now.isoformat()},
        "shadow": {"state": "Monitoring", "updated": now.isoformat()},
    }


def cap(now):
    return {"at": now.isoformat(), "contracts": c.EXPECTED_CONTRACTS, "fresh": 168, "received": 168}


@pytest.fixture
def root(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "centre"
    monkeypatch.setattr(c, "ROOT", root)
    c.prepare(root)
    return root


def test_recorder(root):
    class ReadOnly:
        async def mget(self, keys):
            assert len(keys) == 170
            return [json.dumps(quote(AT))] * 165 + [
                None,
                "broken",
                json.dumps(quote(AT, age=90)),
                "22600",
                "50000",
            ]

    items = [("NIFTY", str(i), *ITEM[2:]) for i in range(168)]
    rows = run(c.capture(ReadOnly(), items, AT))
    assert sum(x[-1] for x in rows) == 165
    with closing(c.connect(root)) as db:
        record(db, rows)
        record(db, rows)
        assert db.execute("select count(*) from quotes").fetchone()[0] == 168
        assert c.quotes(1)[0]["ask_qty"] == 130
        assert not c.quotes(166)[0]["valid"]


@pytest.mark.parametrize("age", [61, -2])
def test_bad_clock(age):
    assert not row(AT, 100, age)[-1]


def test_missing_quotes_no_fabricated_profit(root):
    with closing(c.connect(root)) as db:
        s = signal()
        s["scores"] = []
        assert missed(db, s, AT)["net"] is None
        record(db, [row(AT, age=1)])
        assert missed(db, s, AT)["state"] == "No fresh entry"
        record(db, [row(AT + timedelta(seconds=10))])
        assert missed(db, s, AT)["state"] == "Pending"
        assert missed(db, s, AT + timedelta(hours=1))["state"] == "Missing exit"
        record(db, [row(AT + timedelta(seconds=910), 98)])
        result = missed(db, s, AT + timedelta(hours=1))
        assert result["basis"] == "ATM proxy" and result["net"] < -170


def test_ambiguous():
    b = ledger(AT)
    b["signals"].append(signal())
    assert compare({"Shadow": b})[0]["Shadow"] == "Ambiguous"


def test_walk_never_uses_future():
    days = [
        {"day": str(i), "Original": 1, "Improved": 2, "Shadow": 5 if i < 20 else -20}
        for i in range(30)
    ]
    assert walk(days[:24])["folds"] == []
    a, b = walk(days)["folds"]
    assert a["pick"] == "Shadow" and a["net"] == -100 and a["delta"] == -105
    assert b["pick"] == "Improved" and b["net"] == 10


def test_alerts():
    d = parts(AT)
    d["shadow"] = {}
    issues = c.health(d, {}, dict(cap(AT), fresh=0), AT)
    assert any("shadow heartbeat" in i for i in issues)
    assert any("coverage" in i for i in issues)
    assert any("ledger" in i for i in issues)


def test_full_day_and_http(root, monkeypatch):
    # The synthetic universe in this test contains just ITEM.
    monkeypatch.setattr(c, "EXPECTED_CONTRACTS", 1)
    start = AT.replace(hour=9, minute=15)
    with closing(c.connect(root)) as db:
        for i in range(375):
            c.capture_integrity(db, start + timedelta(minutes=i), parts(AT)["health"])
        record(
            db,
            [
                row(start + timedelta(minutes=i), 100)
                for i in range(375)
                if i not in (45, 60)
            ],
        )
        record(
            db,
            [
                row(AT - timedelta(seconds=2)),
                row(AT),
                row(AT + timedelta(seconds=10), 110),
                row(AT + timedelta(seconds=30), 97),
                row(AT + timedelta(minutes=15), 107),
            ],
        )
    for slot in c.SLOTS:
        h, m = map(int, slot.split(":"))
        now = AT.replace(hour=h, minute=m)
        books = {k: ledger(now, k == "Shadow") for k in c.BOOKS}
        data = c.build(root, parts(now), books, cap(now), start, now)
    assert data["alerts"] == []
    assert "coverage" in data and "writer" in data
    assert data["reports"][0]["eligible"]
    assert data["validation"]["days"] == 1
    assert data["matched"][0]["Original"] == "SIZED_TO_ZERO"
    assert data["books"]["Original"]["reasons"][0]["priced"] == 1
    miss = data["books"]["Original"]["skipped"][0]
    assert miss["cost"] > 40 and 300 < miss["net"] < 450
    b = data["books"]["Shadow"]
    assert b["fallback"]["net"] == 200
    t = b["trades"][0]
    assert t["delay"] == 2 and t["drift"] == 52
    assert (t["mfe"], t["mae"], t["giveback"]) == (585, 260, 325)
    assert list(t["post"].values()) == [-325] * 3
    c.app.state.data = data

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=c.app), base_url="http://test"
        ) as client:
            html = (await client.get("/")).text
            assert "Trading Intelligence Centre" in html
            assert "System audit" in html and "Account reconciliation" in html
            assert (await client.get("/status")).json()["validation"]["days"] == 1
            assert (await client.get("/report/2026-12-21")).json()["books"]["Shadow"][
                "metrics"
            ]["net"] == 200
            assert (await client.get("/report/2026-12-22")).status_code == 404
            assert (await client.get("/quotes/123")).json()
            assert (await client.post("/status")).status_code == 405

    run(check())


def test_weekend(root):
    now = AT - timedelta(days=2)
    assert not c.build(root, parts(now), {}, cap(now), now, now)["reports"]


def test_cycle_stale_respects_recorded_entry_cutoff():
    now = AT.replace(hour=15, minute=12)
    book = ledger(now, False)
    book["profile"].update(square_off_time="15:15", entry_cutoff_buffer_min=10)
    book["cycle"] = now.replace(minute=4, second=2).isoformat()
    assert c.cycle_stale(book, now)
    book["gates"] = [dict(stage="CYCLE", code="AFTER_ENTRY_CUTOFF", count=1)]
    assert not c.cycle_stale(book, now)
    book["profile"]["entry_cutoff_buffer_min"] = 1
    assert c.cycle_stale(book, now)
    book["profile"]["entry_cutoff_buffer_min"] = 10
    for last in (None, now.replace(minute=1), now - timedelta(days=1), now + timedelta(seconds=5)):
        book["cycle"] = last.isoformat() if last else None
        assert c.cycle_stale(book, now)


def test_cutoff_preserves_heartbeat_and_square_off_checks():
    now = AT.replace(hour=15, minute=16)
    inputs = parts(now)
    inputs["trial"]["updated"] = (now - timedelta(seconds=90)).isoformat()
    book = ledger(now, False)
    book["profile"].update(square_off_time="15:15", entry_cutoff_buffer_min=10)
    book.update(cycle=now.replace(minute=4).isoformat(),
                gates=[dict(stage="CYCLE", code="AFTER_ENTRY_CUTOFF", count=1)],
                positions=[dict(open=True, token="123")])
    issues = c.health(inputs, {"Improved": book}, cap(now), now)
    assert "Improved cycle stale" not in issues
    assert "Improved still open after square-off" in issues
    assert any("trial heartbeat" in msg for msg in issues)


@pytest.mark.parametrize("minute,expected", [(25, True), (26, False), (29, False)])
def test_waiting_worker_matches_signal_window(minute, expected):
    now = AT.replace(hour=15, minute=minute, second=30)
    inputs = parts(now)
    inputs["trial"]["state"] = "Waiting for weekday session"
    inputs["shadow"]["state"] = "Waiting for weekday session"
    inputs["shadow"]["updated"] = (now - timedelta(seconds=90)).isoformat()
    issues = c.health(inputs, {}, dict(cap(now), fresh=167), now)
    for name in ("trial", "shadow"):
        assert (name + " not monitoring during session" in issues) is expected
    assert "shadow heartbeat stale or missing" in issues
    assert any("Incomplete fresh" in msg for msg in issues)
