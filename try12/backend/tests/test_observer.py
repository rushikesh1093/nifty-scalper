"""The observer never attaches to either running ledger in these tests."""

import json
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from scripts import observer as o
from scripts.observer_metrics import (
    alerts,
    compare,
    excursions,
    metrics,
    missed,
    scenario,
)
from tests import test_trio_roundtrip as fixture
from tests.helpers import run

NOW = datetime(2026, 12, 21, 15, 41, tzinfo=o.IST)


def trade(i, net):
    t = NOW - timedelta(hours=4 - i)
    return {
        "id": str(i),
        "signal": str(i),
        "open": False,
        "entry": t.isoformat(),
        "exit": (t + timedelta(minutes=5)).isoformat(),
        "net": net,
        "gross": net + 60,
        "brokerage": 40,
        "tax": 20,
        "strategy": fixture.MOM,
    }


def test_metrics():
    a, b, c = trade(1, 250), trade(2, -200), trade(3, 100)
    m = metrics([b, c, a])
    assert (m["net"], m["profit_factor"], m["drawdown"], m["expectancy"]) == (
        150,
        1.75,
        200,
        50,
    )
    assert m["drawdown_minutes"] == 120
    assert excursions(100, 65, 104, 97, 130) == {"mfe": 260, "mae": 195, "capture": 50}
    assert excursions(100, 65, None, None, 130)["mfe"] is None
    assert metrics([])["win_pct"] is None


def test_alerts_and_pairing():
    x = trade(1, -2450)
    assert alerts([x], NOW)
    stored = {
        "strategy": fixture.MOM,
        "direction": "SELL",
        "at": x["entry"],
        "trade": x,
        "id": "a",
    }
    skipped = dict(
        stored,
        id="b",
        trade=None,
        status="SKIPPED",
        code="MAX_OPEN_POSITIONS",
        shadow_r=0.3,
    )
    assert missed([skipped])[0]["mean_r"] == 0.3
    r = compare([stored], [skipped])
    assert r["counts"]["trial_occupied"] == 1 and r["pairs"][0]["difference"] == 2450
    assert compare([stored, stored], [skipped])["counts"]["ambiguous"] == 1
    assert compare([stored], [stored])["attribution"]["both"] == 0


def test_scenario():
    c = {"strike": 24000, "option_type": "PE", "ltp": 125, "spread_pct": 0.5}
    result = scenario(c, 24000, NOW.date() + timedelta(days=5), NOW, 65, 50)
    assert result["delta"] < 0 and result["gamma"] > 0 and result["decay"] < 0
    assert result["up"] > 0 > result["down"] and 0 < result["even_pct"] < 100


def test_ledger_readonly(tmp_path):
    file = tmp_path / "test.db"
    with sqlite3.connect(file) as db:
        db.execute("CREATE TABLE check_ro(a INTEGER)")

    async def check():
        engine = o.readonly(file)
        async with o.trial(engine) as db:
            assert await db.scalar(text("PRAGMA query_only")) == 1
            with pytest.raises(OperationalError):
                await db.execute(text("INSERT INTO check_ro VALUES(1)"))
        await engine.dispose()

    run(check())


def test_outage_and_reports(tmp_path, monkeypatch):
    monkeypatch.setattr(o, "OUT", tmp_path)
    app = SimpleNamespace(state=SimpleNamespace())
    o.publish(app, {"updated": NOW.isoformat()}, NOW)
    assert "trial unavailable" in app.state.data["alerts"]
    b = {
        "signals": [],
        "positions": [],
        "gates": [],
        "alerts": [],
        "profile": {},
        "evaluated": 0,
    }
    d = {"updated": NOW.isoformat(), "current": b, "trial": b, "comparison": {}}
    o.publish(app, d, NOW)
    report = json.loads((tmp_path / "report-2026-12-21.json").read_text())
    assert report["current"]["metrics"]["net"] == 0 and len(report["incidents"]) == 2
    assert o.gaps([], NOW) == 375
    assert o.gaps([], NOW - timedelta(days=1)) is None


@pytest.mark.parametrize("trial", [True, False])
@pytest.mark.parametrize(
    "name,stamp",
    [
        (fixture.MOM, "2026-10-14T13:00"),
        (fixture.EMA, "2026-10-16T10:00"),
        (fixture.PM, None),
        (fixture.PM, "retry"),
    ],
)
def test_restart_and_observe(runtime_ctx, sqlite_db, monkeypatch, trial, name, stamp):
    # Rebuild strategy state between the real entry and monitor exit, with a fresh engine and empty local price cache.
    engine_cls = fixture.TrialEngine if trial else fixture.pe.PaperEngine
    original = engine_cls.monitor_once

    async def restart(self):
        runner = fixture.sr.strategy_runner
        monkeypatch.setattr(
            runner, "_strategies", {"NIFTY": fixture.build_strategies("NIFTY")}
        )
        await runner._restore_strategy_state()
        assert runner.find_strategy("NIFTY", name).open_positions == 1
        if trial:
            from app.runtime.context import ctx

            ctx().market.local.clear()
        await original(engine_cls())

    monkeypatch.setattr(engine_cls, "monitor_once", restart)
    fixture.test_trio_roundtrip(
        runtime_ctx, sqlite_db, monkeypatch, "trial" if trial else "current", name, stamp
    )

    async def audit():
        now = runtime_ctx.clock.now_ist()
        async with sqlite_db() as db:
            book = await o.snapshot(
                db, "trial" if trial else "current", now - timedelta(hours=1), now
            )
        data = o.summarize(book, now)
        assert len(data["signals"]) == 1
        s = data["signals"][0]
        if stamp == "retry" and not trial:
            assert s["code"] == "SIZED_TO_ZERO" and data["missed"][0]["skipped"] == 1
        else:
            assert s["trade"]["net"] == data["metrics"]["net"]
            assert s["cases"] and s["trade"]["retry"] == (stamp == "retry")
        json.dumps(data, allow_nan=False)

    run(audit())


def test_utc_shadow_replay(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    from scripts.observer_books import stamp
    from tests.test_data_and_shadow import _plan

    monkeypatch.setattr(o, "OUT", tmp_path)
    start = NOW.replace(hour=9, minute=15)
    bars = [
        {
            "timestamp": start + timedelta(minutes=i),
            "open": 22000.0,
            "high": 22002.0,
            "low": 21930.0 if i == 60 else 21998.0,
            "close": 22000.0,
            "volume": 100,
        }
        for i in range(375)
    ]

    class DB:
        async def execute(self, stmt):
            return self

        def mappings(self):
            return self

        def all(self):
            return bars[::-1]

    @asynccontextmanager
    async def fake():
        yield DB()

    monkeypatch.setattr(o, "primary", fake)
    at = stamp(datetime(2026, 12, 21, 4, 45, 2))  # noqa: DTZ001 - SQLite returns naive UTC
    assert "10:15:02" in at
    s = {
        "id": "trial-S1",
        "strategy": fixture.PM,
        "status": "SKIPPED",
        "at": at,
        "plan": _plan(strategy=fixture.PM),
        "shadow_r": None,
    }
    run(o.replay_skips({"signals": [s]}, NOW, {}))
    assert s["shadow_exit"] == "TARGET" and s["shadow_r"] > 0
    bars.pop()
    s.update(shadow_exit=None, shadow_r=None)
    run(o.replay_skips({"signals": [s]}, NOW, {}))
    assert s["shadow_r"] is None


def test_red_flags_and_recovery():
    state = {
        "backend": {
            "status": "ok",
            "redis": "ok",
            "session_valid": True,
            "feed_connected": True,
            "subscriptions": 173,
        },
        "market": {"status": "OK"},
        "chain": {},
        "runner": {"runner_running": True},
        "worker": {"state": "Monitoring", "updated": NOW.isoformat()},
        "current": {"profile": {}},
        "trial": {"profile": {}},
    }
    assert not o.health_checks(state, NOW)
    state["backend"]["redis"] = "down"
    state["runner"]["runner_running"] = False
    assert len(o.health_checks(state, NOW + timedelta(seconds=40))) == 3
    state["backend"]["redis"] = "ok"
    state["runner"]["runner_running"] = True
    assert not o.health_checks(state, NOW)
