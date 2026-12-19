"""Run offline. No live account or broker connections."""

import csv

import pytest
from fastapi.testclient import TestClient

from scripts import strategy_lab as lab


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(lab, "OUT", tmp_path)
    return TestClient(lab.app, headers={"X-Lab": "offline"})


def test_isolation(client):
    assert client.get("/runs").json() == []
    assert client.post("/runs", json={"capital": 90000}).status_code == 422
    assert client.post("/runs", json={"strategy": []}).status_code == 422
    assert (
        client.post("/runs", json={"source": "forward", "capital": 30000}).status_code
        == 422
    )
    assert client.post("/runs", json={"deploy": True}).status_code == 422
    assert client.get("/runs/bad").status_code == 404
    with lab.lock:
        assert client.post("/runs", json={}).status_code == 409
    assert client.post("/runs", json={}, headers={"X-Lab": "bad"}).status_code == 403


def test_profiles(client):
    meta = client.post("/runs", json={"experiment": "second"}).json()
    assert client.get("/runs").json() == [meta]
    results = client.get("/runs/" + meta["id"]).json()["results"]
    assert len(results) == 4
    for r in results:
        name = (
            r["book"] + "-" + ("existing" if r["variant"] == "baseline" else "second")
        )
        with (lab.LOG / "pm_second" / (name + ".csv")).open() as src:
            expected = list(csv.DictReader(src))
        assert len(expected) == len(r["rows"])
        for a, b in zip(r["rows"], expected, strict=True):
            assert a["path"] and a["choices"]
            assert all(
                str(a[k]) == b[k]
                for k in (
                    "at",
                    "strategy",
                    "buy",
                    "sell",
                    "net",
                    "statutory",
                    "exit_time",
                    "strike",
                )
            )
        assert sum(s["result"] == "FILLED" for s in r["decisions"]) == len(expected)


@pytest.mark.parametrize(
    "experiment",
    ["capital", "stress", "strike", "swing", "lock", "confirm", "spread", "remove"],
)
def test_experiments(experiment):
    data = lab.calculate(
        lab.Study(period="recent", book="trial", experiment=experiment)
    )
    assert len(data["results"]) == {"capital": 3, "stress": 4}.get(experiment, 2)
    for item in data["results"]:
        assert item["stats"]["trades"] > 0
        assert all(t["at"][:10] >= "2025-10-23" for t in item["rows"])
        if item["variant"] == "remove":
            assert all(t["strategy"] != lab.PM for t in item["rows"])


def test_snapshots(client, monkeypatch):
    import io

    recorded = lab.calculate(lab.Study(source="recorded", experiment="second"))
    assert len(recorded["results"]) == 4
    for r in recorded["results"]:
        assert r["stats"]["net"] == -138.81 and len(r["rows"][0]["path"]) > 100
    monkeypatch.setattr(
        lab,
        "urlopen",
        lambda *args, **kwargs: io.BytesIO(
            b'{"since":"2026-12-19","updated":"2026-12-19","alerts":[],"current":{"profile":{"capital":80000},"positions":[],"signals":[]}}'
        ),
    )
    assert (
        lab.calculate(lab.Study(source="forward", book="current"))["results"][0][
            "stats"
        ]["trades"]
        == 0
    )


@pytest.mark.parametrize("capital", [30000, 35000, 40000])
def test_size(capital):
    data = lab.calculate(
        lab.Study(
            capital=capital, book="current", strategy=[lab.EMA], period="complete"
        )
    )
    assert all(
        t["strategy"] == lab.EMA and t["planned"] <= capital * 0.02
        for t in data["results"][0]["rows"]
    )
