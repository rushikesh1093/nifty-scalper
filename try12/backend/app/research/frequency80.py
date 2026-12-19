"""Frequency experiments for the ₹80k paper pair. No runner or configuration writes."""

import csv
import json
import logging
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import datetime, time, timedelta
from functools import lru_cache
from unittest.mock import patch

from app.research import budget_model as b
from app.research import metrics
from app.research import pair80 as base
from app.research import quant_review as qr
from app.research.budget_history import ONE, ROOT
from app.research.eight_review import save
from app.research.quant_excursions import LAST, SPLIT, load
from app.research.walkforward import PromotionCriteria
from app.runtime.context import using
from app.strategies.pair_confirmation import aligned_pullback, confirmation_time

OUT = ROOT / "frequency80"
ACTIVE = "active"
# Single changes and combinations declared before the retest.
VARIANTS = {
    ACTIVE: (),
    "normal_AM": ("normal",),
    "all_AM": ("early",),
    "later_PM": ("late",),
    "EMA_aligned": ("aligned",),
    "EMA_longer": ("longer",),
    "EMA_wider": ("wider",),
    "both_windows": ("late", "normal"),
    "both_confirmations": ("normal", "aligned"),
    "EMA_both": ("longer", "wider"),
}


def burst_window(at, regime):
    if time(12, 15) <= at <= time(13, 30):
        return {"base"}
    if time(13, 30) < at <= time(14, 15):
        return {"late"}
    if time(10) <= at < time(11, 30):
        return {"normal", "early"} if regime == "NORMAL" else {"early"}
    return set()


def scan(sessions, index):
    # Evaluate the same production classes on completed bars. Broader signal rules only
    # apply in this offline context. Each candidate still has to pass all sizing checks.
    clock = b.ReplayClock(next(iter(sessions.values()))[0].candles[0]["timestamp"])
    mom = b.strategies.MomentumBurstStrategy()
    mom.WINDOW = (time(10), time(14, 15))
    ema = b.strategies.EMARSIPullback15mStrategy()
    longer = b.strategies.EMARSIPullback15mStrategy()
    longer.TOUCH_LOOKBACK = 5
    wider = b.strategies.EMARSIPullback15mStrategy()
    wider.RSI_LONG, wider.RSI_SHORT = (35.0, 50.0), (50.0, 65.0)
    result = []
    with using(b.sim.research_context(clock, b.budget_params(base.CAPITAL))):
        for s, tail in sessions.values():
            for i in range(20, len(s.candles)):
                at = s.candles[i]["timestamp"]
                if (
                    at.minute % 5
                    or at.time() > time(14, 15)
                    or b.sim._blocked(at.time())
                ):
                    continue
                today = s.candles[:i]
                if at != today[-1]["timestamp"] + ONE:
                    continue
                clock.set(at + timedelta(seconds=2))
                history = (tail + today)[-500:]
                rules = []
                if at.minute % 15 == 0 and at.time() < time(11, 30):
                    rules.extend([(ema, "base"), (longer, "longer"), (wider, "wider")])
                if at.time() >= time(10):
                    rules.append((mom, "burst"))
                seen = set()
                for rule, source in rules:
                    rule.history = history
                    sig = b.sim.run_sync(rule.evaluate(today, {}))
                    if not sig or not confirmation_time(today):
                        continue
                    plan = b.xp.ExitPlan.from_dict(sig.exit_plan)
                    if rule is mom:
                        labels = burst_window(
                            at.time(), b.classify_v2(today, history).vol
                        )
                        risk = plan.sign * (plan.spot_entry - plan.spot_stop)
                        plan = replace(
                            plan,
                            target_r=2.5,
                            spot_target=round(
                                plan.spot_entry + plan.sign * 2.5 * risk, 2
                            ),
                            exit_at=(at + 90 * ONE).strftime("%H:%M"),
                        )
                    else:
                        # Only admit a longer/wider RSI touch when the active rule did not signal.
                        if source != "base" and "base" in seen:
                            continue
                        seen.add(source)
                        aligned = aligned_pullback(
                            plan, today, history, require_follow_through=False
                        )
                        if aligned is None:
                            continue
                        follow = (
                            plan.sign
                            * (plan.spot_entry - index(history, 5)[-2]["close"])
                            > 0
                        )
                        if not follow and source != "base":
                            continue
                        labels = {source} if follow else {"aligned"}
                        plan = aligned
                    filled = plan.at_fill(s.candles[i]["open"])
                    if labels and filled:
                        result.append(
                            {
                                "at": at,
                                "name": rule.name,
                                "idx": i,
                                "spot": sig.spot_price,
                                "plan": filled.to_dict(),
                                "labels": sorted(labels),
                            }
                        )
    return result


def subset(events, label):
    allowed = {"base", *VARIANTS[label]}
    selected = {}
    for e in events:
        if allowed.intersection(e["labels"]):
            selected.setdefault((e["at"], e["name"]), e)
    return list(selected.values())


def cached_evidence():
    # evaluate() groups each strategy independently. Cache unchanged prefixes.
    minimum = PromotionCriteria().min_trades

    @lru_cache(maxsize=8192)
    def status(name, items):
        if len(items) < minimum or round(sum(x[2] for x in items) / len(items), 4) > 0:
            # The caller uses only DISABLED_FOR_RESEARCH. Positive means cannot trigger it.
            return False
        rows = [
            {"strategy": name, "trading_day": d, "entry_time": t, "r_net": r}
            for d, t, r in items
        ]
        from app.services.metrics.strategy_evidence import evaluate

        return evaluate(rows, rule_since={})[name]["status"] == "DISABLED_FOR_RESEARCH"

    def blocked(ledger, rule_since):
        assert rule_since == {}
        grouped = defaultdict(list)
        for r in ledger:
            grouped[r["strategy"]].append(
                (r["trading_day"], r["entry_time"], r["r_net"])
            )
        return {
            k: {"status": "DISABLED_FOR_RESEARCH"}
            for k, v in grouped.items()
            if status(k, tuple(v))
        }

    return blocked


def key(row):
    return row["strategy"], row["at"]


def compare(rows, reference, dates):
    ref = {key(r): r for r in reference}
    actual = {key(t): t for t in rows}
    delta = dict.fromkeys(map(str, dates), 0.0)
    for trades, sign in ((rows, 1), (reference, -1)):
        for t in trades:
            delta[t["trading_day"]] += sign * t["net"]
    # Paired resampling of all months, including months with no additional trades.
    monthly = defaultdict(float)
    for d, x in delta.items():
        monthly[d[:7]] += x
    low, high = metrics.cluster_bootstrap_mean(list(monthly.values()), list(monthly))
    return {
        "added": len(actual.keys() - ref.keys()),
        "lost": len(ref.keys() - actual.keys()),
        "delta_net": round(sum(delta.values()), 2),
        "delta_ex_best_day": round(sum(delta.values()) - max(delta.values()), 2),
        "gain_months": sum(x > 0.005 for x in monthly.values()),
        "loss_months": sum(x < -0.005 for x in monthly.values()),
        "monthly_delta_low": low,
        "monthly_delta_high": high,
    }


def verify_reference(rows, phase, mode):
    # Frozen historical studies used to stop after a single losing session.
    # Use the independently replayed pair when the corrected ledger is present.
    updated = ROOT / "continuation80" / "reference.csv"
    path = updated if updated.exists() else base.OUT / "trades.csv"
    with path.open() as file:
        reference = [
            r
            for r in csv.DictReader(file)
            if r["phase"] == phase
            and r["scenario"] == mode
            and r["version"] == "followup"
        ]

    def fields(row):
        return (
            key(row),
            float(row["strike"]),
            float(row["buy"]),
            float(row["sell"]),
            row["exit_time"],
            float(row["net"]),
        )

    assert list(map(fields, reference)) == list(map(fields, rows)), (
        "Baseline replay changed"
    )


def main():
    logging.disable(logging.WARNING)
    OUT.mkdir(exist_ok=True)
    sessions = {d: v for d, v in load().items() if str(d) <= LAST}
    index = b.eight_strategy.BarIndex(
        [c for s, _ in sessions.values() for c in s.candles]
    )
    with (
        patch.object(b.strategies, "resample", index),
        patch.object(b, "evaluate", cached_evidence()),
    ):
        raw = scan(sessions, index)
        print("Signals", len(raw), Counter(tuple(e["labels"]) for e in raw), flush=True)
        quotes = qr.inputs(raw)
        events = [dict(e, at=e["at"].isoformat()) for e in raw]
        for e, _, _, _ in base.screen(sessions, events):
            e["rule"] = "+".join(e["labels"])
        results, ledgers, decisions = [], [], []
        for phase, dates in [
            ("train", [d for d in sessions if str(d) < SPLIT]),
            ("retest", [d for d in sessions if str(d) >= SPLIT]),
            ("full", list(sessions)),
        ]:
            selected = [
                e
                for e in events
                if dates[0].isoformat() <= e["at"][:10] <= dates[-1].isoformat()
            ]
            for mode, scale, width in [
                ("profile", 1, 0.0025),
                ("double_spread", 1, 0.005),
                ("high_IV", 1.15, 0.0025),
                ("low_IV", 0.85, 0.0025),
                ("complete_sessions", 1, 0.0025),
            ]:
                if phase == "train" and mode not in ("profile", "double_spread"):
                    continue
                ref = None
                for label in VARIANTS:
                    sample = subset(selected, label)
                    if mode == "complete_sessions":
                        sample = [
                            e
                            for e in sample
                            if not sessions[datetime.fromisoformat(e["at"]).date()][
                                0
                            ].missing_minutes
                        ]
                    rows, log = b.run(
                        sample, sessions, base.CAPITAL, mode, scale, width
                    )
                    if label == ACTIVE:
                        ref = rows
                        if phase != "train":
                            verify_reference(rows, phase, mode)
                    desc = {"phase": phase, "mode": mode, "variant": label}
                    summary = base.stats(rows)
                    results.append(
                        dict(
                            **desc,
                            signals=len(sample),
                            **summary,
                            per_trade=round(summary["net"] / max(1, len(rows)), 2),
                            **compare(rows, ref, dates),
                        )
                    )
                    if mode == "profile":
                        ledgers.extend(dict(t, **desc) for t in rows)
                        decisions.extend(dict(t, **desc) for t in log)
                        print(
                            phase,
                            label,
                            len(rows),
                            summary["net"],
                            summary["drawdown"],
                            flush=True,
                        )
                save(OUT / "summary.csv", results)
            if phase == "train":
                ranked = [
                    r
                    for r in results
                    if r["mode"] == "profile"
                    and r["entries"] > results[0]["entries"]
                    and r["delta_ex_best_day"] > 0
                    and any(
                        x["mode"] == "double_spread"
                        and x["variant"] == r["variant"]
                        and x["delta_net"] > 0
                        for x in results
                    )
                ]
                chosen = (
                    max(ranked, key=lambda r: (r["entries"], r["delta_net"]))["variant"]
                    if ranked
                    else ACTIVE
                )
                print("Training choice", chosen, flush=True)
                (OUT / "selection.json").write_text(
                    json.dumps({"chosen": chosen, "variants": VARIANTS}, indent=2)
                )
        save(OUT / "trades.csv", ledgers)
        save(OUT / "decisions.csv", decisions)
        save(
            OUT / "coverage.csv",
            [
                {
                    "at": e["at"],
                    "strategy": e["name"],
                    "labels": e["rule"],
                    "chain": bool(e["chain"]),
                    "skip": e["skip"],
                }
                for e in events
            ],
        )
        for label in dict.fromkeys([ACTIVE, chosen]):
            archive = [
                dict(e, at=datetime.fromisoformat(e["at"]))
                for e in subset(events, label)
            ]
            rows, log = base.recorded(archive, sessions, quotes)
            save(OUT / (label + "-recorded.csv"), rows)
            save(OUT / (label + "-recorded-decisions.csv"), log)


if __name__ == "__main__":
    main()
