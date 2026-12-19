from datetime import date, time

from app.research import frequency80 as f
from app.services.metrics.strategy_evidence import evaluate


def test_option_fallback_preserves_primary_ranking_and_budget():
    from types import SimpleNamespace

    from app.core.paper_budget import budget_params
    from app.research.frequency_strikes import fallback

    def rank(event, at, expiry, iv, width, profile, fraction, qty):
        assert profile.max_otm_strikes == 2
        assert profile.max_risk_per_trade_pct == 2 and profile.capital == 80000
        return [SimpleNamespace(strike=x) for x in (23100, 23050, 23000)]

    profile = budget_params(80000)
    choices = fallback(rank, ("test",))(
        {"name": "test", "spot": 23000}, None, None, 0.14, 0.0025, profile, None, 65
    )
    assert [c.strike for c in choices] == [23050, 23000, 23100]
    assert profile.max_otm_strikes == 1


def test_session_boundaries():
    assert f.burst_window(time(9, 55), "NORMAL") == set()
    assert f.burst_window(time(10), "HIGH") == {"early"}
    assert f.burst_window(time(10), "NORMAL") == {"early", "normal"}
    assert not f.burst_window(time(11, 30), "NORMAL")
    assert f.burst_window(time(12, 15), "HIGH") == {"base"}
    assert f.burst_window(time(13, 30), "NORMAL") == {"base"}
    assert f.burst_window(time(14, 15), "NORMAL") == {"late"}
    assert not f.burst_window(time(14, 20), "NORMAL")


def test_no_duplicate_signal_and_no_lookahead():
    events = [
        {"at": 1, "name": "A", "labels": ["longer"]},
        {"at": 1, "name": "A", "labels": ["wider"]},
        {"at": 2, "name": "B", "labels": ["base"]},
    ]
    assert f.subset(events, "active") == [events[2]]
    assert f.subset(events, "EMA_both") == [events[0], events[2]]
    assert f.subset(events, "EMA_wider") == [events[1], events[2]]


def test_evidence_cache_preserves_blocks():
    check = f.cached_evidence()
    ledger = []
    for i, v in enumerate([-1, 2, -1, -1, 0, 1]):
        ledger.append(
            {
                "strategy": "A",
                "trading_day": f"2025-02-0{i + 1}",
                "entry_time": "10:00",
                "r_net": v,
            }
        )
        blocked = {
            k
            for k, x in evaluate(ledger, rule_since={}).items()
            if x["status"] == "DISABLED_FOR_RESEARCH"
        }
        assert set(check(ledger, {})) == blocked


def test_compare_counts_displacements_and_cost_of_missed_trades():
    dates = [date(2024, 3, d) for d in (4, 5, 6)]
    rows = [
        {"strategy": "A", "at": i, "trading_day": str(d), "net": i * 100}
        for i, d in enumerate(dates, 1)
    ]
    report = f.compare(rows[1:], rows[:2], dates)
    assert report["added"] == report["lost"] == 1
    assert report["delta_net"] == 200 and report["delta_ex_best_day"] == -100
