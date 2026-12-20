import asyncio
import os
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from scripts import research_service as r
from scripts import workspace as w


@pytest.fixture
def unit(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "ROOT", tmp_path)
    monkeypatch.setattr(w, "PAUSE", tmp_path / "pause")
    monkeypatch.setattr(w, "listening", lambda p: False)
    monkeypatch.setattr(w, "ours", lambda p, pid: True)
    for path in w.FILES.values():
        target = tmp_path / path
        target.parent.mkdir()
        target.write_text("untouched")
    calls = []

    def start(p, combined):
        calls.append((p, combined))
        return SimpleNamespace(pid=90, poll=lambda: None)

    monkeypatch.setattr(w, "launch", start)
    return w.Supervisor(), calls


def live():
    return {p: os.getpid() for p in w.PORTS}


def ready():
    return dict.fromkeys(w.PORTS, "Ready")


def test_adopt_slow_and_duplicate(unit):
    worker, calls = unit
    states = ready()
    for p in w.PORTS:
        states[p] = "No response"
        assert (
            worker.reconcile(live(), states, True, False, 0)[w.PORTS[p]]["status"]
            == "No response"
        )
    worker.reconcile({}, {}, True, False, 90)
    assert not calls


def test_boot_order_and_merge(unit):
    worker, calls = unit
    worker.reconcile({}, {}, False, False, 0)
    assert not calls
    worker.reconcile({}, {}, True, False, 1)
    assert calls == [(8000, False)]
    for t in [10, 20, 100]:
        worker.reconcile({8000: os.getpid()}, {8000: "Ready"}, True, False, t)
    assert calls == [
        (8000, False),
        (8018, False),
        (8022, False),
        (8020, True),
        (3000, False),
    ]
    assert all((w.ROOT / f).read_text() == "untouched" for f in w.FILES.values())


def test_missing_ledger_and_pause(unit):
    worker, calls = unit
    listeners = live()
    listeners.pop(8022)
    worker.reconcile(listeners, ready(), True, True, 0)
    assert not calls
    (w.ROOT / w.FILES[8022]).unlink()
    assert (
        worker.reconcile(listeners, ready(), True, False, 10)["Shadow"]["status"]
        == "Ledger missing"
    )
    assert not calls


def test_port_conflict(unit):
    worker, calls = unit
    states = ready()
    states[8000] = "Unexpected service"
    worker.reconcile({8000: os.getpid()}, states, True, False, 0)
    assert not calls


def test_real_disposable_crash_and_backoff(unit, monkeypatch):
    worker, calls = unit
    ports = live()
    ports.pop(8018)

    def crash(p, combined):
        assert p == 8018 and not combined
        child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(7)"])
        assert child.wait(timeout=10) == 7
        calls.append(child.pid)
        return child

    monkeypatch.setattr(w, "launch", crash)
    for t in [0, 1, 30, 60, 65, 90, 100]:
        state = worker.reconcile(ports, ready(), True, False, t)
    assert len(calls) == 3 and state["Improved"]["status"] == "Restart backoff"
    worker.reconcile(ports, ready(), True, False, 1000)
    assert len(calls) == 4


def test_research_job(tmp_path, monkeypatch):
    monkeypatch.setattr(r.lab, "OUT", tmp_path)
    client = TestClient(r.research, headers={"X-Lab": "offline"})
    assert client.get("/health").json()["combined"]
    assert client.post("/runs", json={}, headers={"X-Lab": "bad"}).status_code == 403
    with r.jobs:
        assert client.post("/runs", json={}).status_code == 409
    assert (
        client.post("/runs", json={"source": "recorded", "capital": 30000}).status_code
        == 422
    )
    res = client.post("/runs", json={"source": "recorded"})
    assert res.status_code == 200, res.text
    assert client.get("/runs").json() == [res.json()]
    assert client.get("/runs/" + res.json()["id"]).json()["results"]


def test_combined_dispatch(monkeypatch):
    monkeypatch.setattr(r.observer.app.state, "data", {"alerts": []}, raising=False)
    monkeypatch.setattr(
        r.intelligence.app.state, "data", {"service": "intelligence"}, raising=False
    )

    async def check():
        for port, path, key in [
            (8020, "status", "alerts"),
            (8021, "health", "combined"),
            (8023, "status", "service"),
        ]:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=r.dispatch),
                base_url=f"http://127.0.0.1:{port}",
            ) as client:
                assert key in (await client.get("/" + path)).json()

    asyncio.run(check())
