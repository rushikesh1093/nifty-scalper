"""Read-only sensitivity analysis of saved forward-test candidates. No parameter fitting."""
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

from app.research import eight_review as review, eight_strategy
from app.research.walkforward import COST_MODELS, apply_costs
from app.services.trading.regime_v2 import classify_v2


def select(rows, directional, vol_filter):
    busy, counts, kept = {}, Counter(), []
    for row in rows:
        if vol_filter and row["variant"] == "MorningPullback" and row["vol"] == "LOW":
            continue
        day = row["day"]
        key = (day, row["side"] if directional else "ALL")
        if counts[day] >= 2 or row["entry_time"] <= busy.get(key, ""):
            continue
        kept.append(row)
        counts[day] += 1
        busy[key] = row["exit_time"]
    return kept


def summarize(name, rows, dates):
    # Sample overlapping two-week blocks of sessions, including no-trade days.
    pnl, count = Counter(), Counter()
    stress = Counter()
    for r in rows:
        day = r["day"]
        pnl[day] += r["r_net"]
        count[day] += 1
        stress[day] += apply_costs(r, COST_MODELS["HARSH"])["r_net"]
    rng = np.random.default_rng(14122026)
    start = rng.integers(0, len(dates), (10000, (len(dates)+9)//10))
    totals = []
    for series in (count, pnl, stress):
        v = np.array([series[d] for d in dates])
        total = np.zeros(len(start))
        for offset in range(10):
            total += v[(start[:, :(len(dates)+9-offset)//10] + offset) % len(v)].sum(axis=1)
        totals.append(total)
    n, normal, harsh = totals
    def interval(samples):
        return [round(float(x), 4) for x in np.quantile(samples[n>0] / n[n>0], [.025,.975])]
    def remainder(series):
        return round(sum(series.values()) - sum(sorted(series.values(), reverse=True)[:5]), 3)
    full = sum(pnl.values())
    stressed = sum(stress.values())
    return dict(sample=name, trades=len(rows), sessions=len(count), net=round(full, 3),
                harsh=round(stressed, 3), early=round(sum(v for d,v in pnl.items() if d<review.SPLIT),3),
                later=round(sum(v for d,v in pnl.items() if d>=review.SPLIT),3),
                less_best_5_days=remainder(pnl), harsh_less_best_5_days=remainder(stress),
                extra_points_to_zero=round(full / sum(1/r["risk_pts"] for r in rows), 3),
                mean=round(full/len(rows),4), ci=interval(normal), harsh_ci=interval(harsh))


def main():
    root = Path(__file__).resolve().parents[4] / "research"
    out = root / "eight"
    history = eight_strategy.history(root / "nifty_history.db", True)
    if json.loads((out/"experiments/coverage.json").read_text()) != history.quality:
        raise ValueError("Regenerate the experimental ledger for the new data coverage first.")
    rows = [r for r in review.load(out/"experiments/trades.csv")
            if r["variant"] in ("Momentum2R", "MorningPullback")]
    by_day = defaultdict(list)
    for r in rows:
        by_day[r["day"]].append(r)
    dates, tail, complete = [], [], set()
    for s in history.sessions:
        day = str(s.day)
        dates.append(day)
        if not s.missing_minutes:
            complete.add(day)
        for r in by_day[day]:
            idx = r["entry_idx"]
            assert s.candles[idx]["timestamp"].strftime("%H:%M") == r["entry_time"]
            today = s.candles[:idx]
            r["vol"] = classify_v2(today, (tail+today)[-500:]).vol
        tail = (tail + s.candles)[-500:]
    baseline = select(rows, False, False)
    with (out/"portfolio.csv").open() as f:
        saved = [r for r in csv.DictReader(f) if r["group"] == "EXPLORATORY_PAIR"]
    def identity(rs):
        return [(r["day"], r["entry_time"], r["variant"], float(r["r_net"])) for r in rs]
    assert identity(saved) == identity(baseline)
    pair = select(rows, True, True)
    samples = {"published": baseline, "direction_only": select(rows, True, False),
               "vol_only": select(rows, False, True), "both": pair,
               "both_complete": [r for r in pair if r["day"] in complete]}
    for v in ("Momentum2R", "MorningPullback"):
        samples[v] = [r for r in pair if r["variant"] == v]
    results = [summarize(k, rs, dates) for k, rs in samples.items()]
    review.save(out/"pair_diagnostics.csv", results)
    review.save(out/"pair_filtered.csv", pair)
    for result in results:
        print(result)


if __name__ == "__main__":
    main()
