"""Compare new entry rules with the saved original simulations, one strategy at a time."""
import argparse
from collections import Counter
import json
from pathlib import Path
from unittest.mock import patch

from app.research import eight_review as review, eight_strategy as runner, sim
from app.research.walkforward import COST_MODELS, apply_costs
from app.services.market_data.prev_session import resolve
from app.strategies import strategies
from app.research.replacement_candidates import REPLACEMENTS, SECOND_ROUND, THIRD_ROUND, FOURTH_ROUND
from app.strategies.names import PAPER_REPLACEMENTS

TARGETS = (1.5, 2, 3, None)


def evaluate_candidate(factory, sessions, target):
    def create():
        instance = factory()
        instance.target_r = target
        return instance
    variant = f"{target}R" if target else "EOD"
    trades = sim.run_days(create, sessions, [], None, variant, feature_fn=runner.features)
    return [apply_costs(t.row(), COST_MODELS["MEASURED"]) for t in trades]


def training(rows):
    train = [r for r in rows if r["day"] < review.SPLIT]
    s = review.score(train)
    halves = [round(sum(r["r_net"] for r in train if (r["day"] < review.MID) == early), 3)
              for early in (True, False)]
    passed = (s["n"] >= 100 and s["sessions"] >= 60 and min(halves) > 0
              and s["stress_r"] > 0 and (s["profit_factor"] or 0) >= 1.1)
    return dict(year1=halves[0], year2=halves[1], passed=passed, **s)


def review_one(factory, sessions, targets=TARGETS):
    # Screen exits on early sessions only. Replay the chosen rule on the complete series.
    early = [s for s in sessions if str(s.day) < review.SPLIT]
    variants = []
    for target in targets:
        rows = evaluate_candidate(factory, early, target)
        variants.append(dict(strategy=factory.name, target_r=target, **training(rows)))
    best = max(variants, key=lambda x: (x["passed"], x["n"] >= 100, x["stress_r"]))
    rows = evaluate_candidate(factory, sessions, best["target_r"])
    assert training(rows)["stress_r"] == best["stress_r"]
    result = review.compare(factory.name, rows[0]["variant"] if rows else "EMPTY", rows, best["passed"])
    return rows, variants, result


def audit(sessions, store, out):
    """Replay exactly the registered rules, including their selected exit plans."""
    days = {str(s.day): s for s in sessions}
    prior = {str(s.day): p for s, p in zip(sessions[1:], sessions)}
    registered = {s.name: type(s) for s in strategies.build_strategies()}
    results, trades = [], []
    for old, name in PAPER_REPLACEMENTS.items():
        factory = registered[name]
        rows = evaluate_candidate(factory, sessions, factory.target_r)
        # The original spot simulator derives levels even from a partial day.
        # Apply the paper resolver without a broker daily fallback in this audit.
        raw_count = len(rows)
        if factory.NEEDS_PREV_SESSION:
            rows = [r for r in rows if resolve(days[r["day"]].day, prior[r["day"]].candles).levels]
        full = [r for r in rows if not days[r["day"]].missing_minutes and (
            not factory.NEEDS_PREV_SESSION or not prior[r["day"]].missing_minutes)]
        result = review.compare(name, rows[0]["variant"] if rows else "EMPTY",
                                rows, training(rows)["passed"])
        result.update(replaces=old, rejected_previous_session=raw_count-len(rows), complete_n=len(full),
                      complete_net=review.cost_total(full, "MEASURED"),
                      complete_stress=review.cost_total(full))
        results.append(result)
        trades.extend(rows)
        print(name, result["all_net"], result["all_stress"], flush=True)
    quotes = review.quote_replay(trades, store)
    for result in results:
        matches = [q for q in quotes if q["strategy"] == result["strategy"] and q["status"] == "MATCH"]
        result.update(quote_matches=len(matches),
                      quote_net_inr=round(sum(q["net_inr"] for q in matches), 2) if matches else None)
    review.save(out/"paper.csv", results)
    review.save(out/"paper-trades.csv", trades)
    review.save(out/"paper-quotes.csv", quotes)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path("../../research"))
    parser.add_argument("--local", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--round", type=int, choices=(1, 2, 3, 4), default=1)
    mode.add_argument("--audit", action="store_true")
    parser.add_argument("--out", type=Path, default=Path("../../research/replacements"))
    args = parser.parse_args()
    root, out = args.root, args.out
    if args.round > 1:
        out = out/{2: "second", 3: "third", 4: "fourth"}[args.round]
    out.mkdir(parents=True, exist_ok=True)
    dataset = runner.history(root/"nifty_history.db", args.local)
    if json.loads((root/"eight/fixed/coverage.json").read_text()) != dataset.quality:
        raise ValueError("History coverage changed. Regenerate the fixed comparison first.")
    (out/"coverage.json").write_text(json.dumps(dataset.quality, indent=2))
    base = review.load(root/"eight/fixed/trades.csv")
    index = runner.BarIndex([bar for day in dataset.sessions for bar in day.candles])
    results, grid, trades = [], [], []
    with patch.object(strategies, "resample", index):
        if args.audit:
            return audit(dataset.sessions, review.quote_store(root, args.local), out)
        group = {2: SECOND_ROUND, 3: THIRD_ROUND, 4: FOURTH_ROUND}.get(args.round, {})
        pairs = ([(old, cls) for old, classes in group.items() for cls in classes]
                 if args.round > 1 else list(REPLACEMENTS.items()))
        for old, factory in pairs:
            print("Testing", old, "->", factory.name, flush=True)
            rows, variants, result = review_one(factory, dataset.sessions,
                                                (2, 3, None) if args.round >= 3 else TARGETS)
            original = [r for r in base if r["strategy"] == old]
            results.append(dict(replaces=old, **review.compare(old, "ORIGINAL", original)))
            results.append(dict(replaces=old, **result))
            grid.extend(variants)
            trades.extend(rows)
            print({k: result.get(k) for k in ("model", "train_net", "train_stress", "all_net",
                   "all_stress", "n", "total_r", "profit_factor", "status")}, flush=True)
            review.save(out/"training.csv", grid)
            review.save(out/"results.csv", results)
            review.save(out/"trades.csv", trades)
    store = review.quote_store(root, args.local)
    quotes = review.quote_replay(trades, store)
    review.save(out/"quotes.csv", quotes)
    print("Quote coverage", Counter(q["status"] for q in quotes), flush=True)


if __name__ == "__main__":
    main()
