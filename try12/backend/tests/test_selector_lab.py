"""Contract comparison runs entirely on the offline archive."""

from datetime import datetime, timedelta
from types import SimpleNamespace

from app.research import selector_lab as s
from app.research.quality80 import events
from scripts import strategy_lab as lab


def test_no_same_day_or_future_data():
    sessions, signals = lab.archive()
    es = events(signals, ["mom_normal_15", "pm_normal_15"])
    h = s.history(es, sessions)
    seen = {}
    for e in es:
        day = e["at"][:10]
        key = e["at"], e["name"]
        assert len(h[key]) <= 100
        assert seen.setdefault((day, e["name"]), h[key]) == h[key]
    assert s.history(es[:250], sessions) == {
        (e["at"], e["name"]): h[e["at"], e["name"]] for e in es[:250]
    }
    assert max(map(len, h.values())) == 100


def test_liquidity_and_legacy_filter_parity():
    _, signals = lab.archive()
    e = next(x for x in events(signals, []) if not x["skip"])
    at = datetime.fromisoformat(e["at"])
    p = s.b.budget_params(80000)
    clock = s.b.ReplayClock(at + timedelta(seconds=2))
    f = SimpleNamespace(base_amount=32000)
    with s.b.using(s.b.sim.research_context(clock, p)):
        args = e, at, e["expiry"], e["vix"] / 100, 0.0025, p, f, 65
        original = s.b.contracts(*args)
        assert original
        new = [s.candidate(*args, i) for i in (0, 1)]
        for c in original:
            alt = next(a for a in new if a and a.strike == c.strike)
            assert c.score == alt.score and c.ask == alt.ask
        for bad in [
            (90, 100, 80, 100000, 50000),
            (90, 89, 90, 1, 50000),
            (90, 89, 90, 100000, 4),
        ]:
            assert s.candidate(*args, -1, bad) is None


def test_selector_replay():
    report = lab.calculate(
        lab.Study(experiment="selector", book="current", period="recent")
    )
    a, b, c = report["results"]
    assert [v["variant"] for v in (a, b, c)] == ["baseline", "expanded", "intelligent"]
    assert all(len(v["rows"]) > 0 for v in (a, b, c))
    for item in [b, c]:
        for row in item["rows"]:
            choices = row["choices"]
            assert any(
                x["strike"] == row["strike"] and x["expiry"] == row["expiry"]
                for x in choices
            )
            assert all(x["decay"] <= 0 and x["gamma"] >= 0 for x in choices)
            if item is c and choices[0]["n"] >= 20:
                values = [x["ev"] for x in choices]
                assert values == sorted(values, reverse=True)
            assert row["planned"] <= (1200 if row["strategy"] == lab.PM else 1600)
    assert any(len({x["expiry"] for x in r["choices"]}) > 1 for r in c["rows"])
