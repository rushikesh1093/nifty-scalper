from contextlib import closing
import sqlite3
from datetime import datetime, timedelta

from scripts import intelligence as intel
from scripts.intel_analysis import DDL, record, sample

AT = datetime(2026, 12, 30, 10, tzinfo=intel.IST)
GROUPS = [
    ("NIFTY", "2027-01-05"), ("NIFTY", "2027-01-12"),
    ("BANKNIFTY", "2027-01-25"), ("BANKNIFTY", "2027-02-23"),
]


def snapshot(at, wide=(), missing=(), stale=(), *, groups=GROUPS):
    rows = []
    for i in range(168):
        name, expiry = groups[i // 42]
        contract = (name, str(i), expiry, 25000 + i, "CE", 65)
        ts = at - timedelta(seconds=61 if i in stale else 0)
        tick = dict(best_bid=100, best_ask=110 if i in wide else 101,
                    ltp=100, ts=ts.isoformat())
        rows.append(sample(at, contract, {} if i in missing else tick, 25000))
    return rows


def test_research_spread_does_not_disqualify_trading_but_held_gap_remains():
    rows = snapshot(AT, wide=[150])
    cap = intel.capture_summary(rows, AT)
    assert cap["trading_contracts"] == cap["trading_valid"] == 126
    assert cap["valid"] == 167 and cap["trading_wide"] == 0
    assert cap["wide_tokens"] == ["150"]
    trade = dict(id="held", token="150", entry=AT.isoformat(), exit=AT.isoformat())
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(DDL)
        record(db, rows)
        cov = intel.session_coverage(db, AT, {"Improved": {"trades": [trade]}})
    assert cov["trading_minutes"] == cov["fresh_minutes"] == 1
    assert cov["complete_minutes"] == 0
    assert ["Improved", "held", "missing contract minute"] in cov["trade_gaps"]


def test_strict_snapshots_no_splicing_no_partial_universe():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(DDL)
        record(db, snapshot(AT, wide=[1]))
        record(db, snapshot(AT + timedelta(seconds=10), wide=[45]))
        record(db, snapshot(AT + timedelta(minutes=1))[:-1])
        record(db, snapshot(AT + timedelta(minutes=2), wide=[90]))
        cov = intel.session_coverage(db, AT, {})
    assert cov["fresh_minutes"] == 2
    assert cov["trading_minutes"] == cov["complete_minutes"] == 0


def test_reasons_and_validation_are_separate():
    cap = intel.capture_summary(snapshot(AT, missing=[0], stale=[1], wide=[2, 127]), AT)
    assert cap["quote_issues"]["missing"] == ["0"]
    assert cap["quote_issues"]["stale"] == ["1"]
    assert set(cap["quote_issues"]["wide"]) == {"2", "127"}
    assert cap["trading_wide"] == 1
    books = {name: {"evaluated": 1, "metrics": {"open": 0}} for name in intel.BOOKS}
    checks = {k: [] for k in intel.SLOTS}
    cov = dict(trading_minutes=350, complete_minutes=113, trade_gaps=[])
    assert intel.validation_reasons(books, [], checks, cov) == []
    cov["trade_gaps"] = [["Improved", "held", "missing contract minute"]]
    assert intel.validation_reasons(books, [], checks, cov) == ["Incomplete execution evidence"]
    cov.update(trading_minutes=349, complete_minutes=375, trade_gaps=[])
    assert intel.validation_reasons(books, [], checks, cov)


def test_one_day_fallback_and_expired_contracts():
    tomorrow = ("NIFTY", "2026-12-31")
    groups = [tomorrow, ("NIFTY", "2026-12-30")]
    assert intel.eligible_groups(groups, AT.replace(hour=9, minute=16)) == {tomorrow}
    assert not intel.eligible_groups(groups, AT.replace(hour=15))
    assert intel.eligible_groups(groups + GROUPS, AT) == set(GROUPS[:3])


# Both BANKNIFTY expiries are physically present, but neither is tradable.
NIFTY_ONLY = GROUPS[:2] + [("BANKNIFTY", "2026-12-30"), ("BANKNIFTY", "2027-02-03")]


def coverage_for(rows):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(DDL)
        record(db, rows)
        return intel.session_coverage(db, AT, {})


def test_only_nifty_eligible_counts_all_84_quotes():
    assert intel.eligible_groups(NIFTY_ONLY, AT) == set(GROUPS[:2])
    rows = snapshot(AT, groups=NIFTY_ONLY)
    cap = intel.capture_summary(rows, AT)
    assert cap["trading_contracts"] == cap["trading_valid"] == 84
    cov = coverage_for(rows)
    assert cov["trading_minutes"] == cov["complete_minutes"] == cov["fresh_minutes"] == 1

    # A wide research-only quote still fails the strict full-chain metric.
    cov = coverage_for(snapshot(AT, wide=[84], groups=NIFTY_ONLY))
    assert cov["trading_minutes"] == cov["fresh_minutes"] == 1
    assert cov["complete_minutes"] == 0


def test_only_nifty_eligible_still_requires_every_eligible_quote_and_full_chain():
    for defect in ({"missing": [0]}, {"stale": [42]}, {"wide": [83]}):
        assert coverage_for(snapshot(AT, groups=NIFTY_ONLY, **defect))["trading_minutes"] == 0
    rows = snapshot(AT, groups=NIFTY_ONLY)
    assert coverage_for(rows[:-1])["trading_minutes"] == 0


def test_no_eligible_expiry_cannot_count_as_a_trading_minute():
    groups = [("NIFTY", "2026-12-30"), ("NIFTY", "2027-02-03")] + NIFTY_ONLY[2:]
    assert not intel.eligible_groups(groups, AT)
    cov = coverage_for(snapshot(AT, groups=groups))
    assert cov["complete_minutes"] == 1
    assert cov["trading_minutes"] == 0
