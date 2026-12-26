"""Offline one-change-at-a-time test of the shared paper account."""

import logging
from collections import Counter
from dataclasses import replace
from datetime import date
from unittest.mock import patch

from app.research.continuation80 import EMA, MOM, OUT, PM, SPLIT, plans, replay, save, x
from app.research.continuation_exit import inputs
from app.research.continuation_risk import variants
from app.research.continuation_verify import SELECTED

DEST = OUT / "quality"
CFG = dict(variants())[SELECTED]
NAMES = (MOM, EMA, PM)
TESTS = [
    "base",
    "mom_morning_normal",
    "mom_late",
    "mom_extra_strike",
    "mom_2R",
    "ema_low",
    "ema_high_pm",
    "ema_stop5",
    "ema_stop10",
    "ema_extra_strike",
    "pm_second",
    "pm_high",
    "pm_stop15",
    "pm_extra_strike",
    "pm_15pct",
]
# pm_stop15 = 15 min swing, pm_15pct = 15% premium stop


# For rejected plans only, retry the same signal with a smaller premium
# stop in conjunction with the unchanged structural index stop.
FALLBACKS = {
    "all": lambda e: True,
    "confirmed": lambda e: e["vol"] == "NORMAL" and e["strong_close"],
    "normal": lambda e: e["vol"] == "NORMAL",
    "trend": lambda e: e["trend"],
    "strong": lambda e: e["strong_close"],
    "aligned": lambda e: e["trend"] and e["strong_close"],
}
EXTRA = [
    f"{prefix}_{condition}_{stop}"
    for prefix in ("mom", "ema", "pm")
    for condition in FALLBACKS
    for stop in (12, 15)
]


def annotate(sessions, signals):
    for e in signals:
        bars = sessions[date.fromisoformat(e["at"][:10])][0].candles
        sign = 1 if e["signal"]["side"] == "BUY" else -1
        e["trend"] = sign * (e["spot"] - bars[0]["open"]) > 0
        high, low = e["high5"], e["low5"]
        e["strong_close"] = sign * (e["spot"] - (high + low) / 2) >= 0.25 * (high - low)


def events(signals, labels):
    result = []
    cfg = replace(
        CFG,
        first_only="pm_second" not in labels,
        pm="all" if "pm_high" in labels else "quiet",
        pm_stop=0.15 if "pm_15pct" in labels else 0.20,
    )
    for e in signals:
        t = e["at"][11:16]
        n = e["name"]
        items = plans([e], cfg)
        if n == MOM:
            if not items and not (
                (
                    "mom_morning_normal" in labels
                    and t < "11:30"
                    and e["vol"] == "NORMAL"
                )
                or ("mom_late" in labels and t > "13:30")
            ):
                continue
            item = x.prepare(e, target=2 if "mom_2R" in labels else 2.5)
            if item:
                item["lock_r"] = 0
        elif n == EMA:
            if not items and not (
                "ema_high_pm" in labels and t >= "12:15" and e["vol"] == "HIGH"
            ):
                continue
            stop = (
                5
                if t >= "12:15" or "ema_stop5" in labels
                else 10
                if "ema_stop10" in labels
                else None
            )
            item = x.prepare(e, stop)
            if item and "ema_low" in labels and item["skip"] == "LOW_VOL":
                item["skip"] = None
        elif n == PM and items:
            item = items[0]
            if "pm_stop15" in labels:
                alt = x.prepare(e, 15)
                if not alt:
                    continue
                item.update(plan=alt["plan"], rule=alt["rule"])
        else:
            continue
        if item:
            result.append(item)
            for label in labels:
                if label not in EXTRA:
                    continue
                prefix, condition, stop = label.split("_")
                if n == {"mom": MOM, "ema": EMA, "pm": PM}[prefix] and FALLBACKS[
                    condition
                ](e):
                    retry = dict(item, sl_pct=int(stop) / 100, rule=label)
                    if label in ("mom_normal_15", "pm_normal_15"):
                        retry["trial_retry"] = True
                    result.append(retry)
    return sorted(result, key=lambda e: (e["at"], e["name"] == PM, e["name"]))


def score(rows):
    info = x.stats(rows)
    days = Counter(t["trading_day"] for t in rows)
    return dict(
        **info,
        active_days=len(days),
        two=sum(v == 2 for v in days.values()),
        avg=round(info["net"] / len(rows), 2) if rows else 0,
        win_rate=round(100 * info["wins"] / len(rows), 2) if rows else 0,
        chain_matches=sum((t["at"], t["strategy"]) in matched for t in rows),
    )


def run(label, mode):
    labels = label.split("+")
    scope = [
        n
        for n, prefix in zip(NAMES, ("mom", "ema", "pm"))
        if prefix + "_extra_strike" in labels
    ]

    def ranked(e, *args):
        if e["name"] not in scope:
            return original(e, *args)
        a = list(args)
        a[4] = replace(a[4], max_otm_strikes=3 if e["name"] == EMA else 2)
        atm = round(e["spot"] / 50) * 50
        return sorted(original(e, *a), key=lambda c: abs(c.strike - atm) > 50)

    es = events(signals, labels)
    if mode == "complete_sessions":
        es = [
            e
            for e in es
            if not sessions[date.fromisoformat(e["at"][:10])][0].missing_minutes
        ]

    # Preserve the two-stage preference on EMA. Only try the extra strike after existing choices.
    def rank(e, *args):
        if e["name"] == EMA:
            a = list(args)
            a[4] = replace(a[4], max_otm_strikes=3 if EMA in scope else 2)
            atm = round(e["spot"] / 50) * 50
            return sorted(
                original(e, *a), key=lambda c: (max(1, abs(c.strike - atm) / 50), c.ltp)
            )
        return ranked(e, *args)

    with patch.object(x.b, "contracts", rank):
        rows, log = replay(es, sessions, replace(CFG, extra=False), mode)
    for period, subset in [
        ("full", rows),
        ("early", [t for t in rows if t["trading_day"] < SPLIT]),
        ("recent", [t for t in rows if t["trading_day"] >= SPLIT]),
    ]:
        for n in ("ALL", *NAMES):
            data = subset if n == "ALL" else [t for t in subset if t["strategy"] == n]
            scores.append(
                dict(test=label, mode=mode, period=period, strategy=n, **score(data))
            )
    if mode == "profile":
        if label == "base":
            save(DEST / "decisions.csv", log)
        if label.startswith("mom_normal_15+") or label in (
            "pm_normal_15",
            "pm_confirmed_15",
        ):
            save(DEST / (label + "-attempts.csv"), log)
        save(DEST / (label + ".csv"), rows)
        if label == "base":
            for n in NAMES:
                print(
                    n,
                    Counter(d["result"] for d in log if d["strategy"] == n),
                    flush=True,
                )
        ref = {(r["strategy"], r["at"]): r for r in (baseline or rows)}
        now = {(r["strategy"], r["at"]): r for r in rows}
        for kind, keys, book in [
            ("added", now.keys() - ref.keys(), now),
            ("displaced", ref.keys() - now.keys(), ref),
        ]:
            data = sorted([book[k] for k in keys], key=lambda r: r["at"])
            changes.append(dict(test=label, change=kind, **score(data)))
        print(
            label,
            [(r["entries"], r["net"], r["drawdown"], r["avg"]) for r in scores[-12::4]],
            flush=True,
        )
    if label in ("base", "pm_all_15") and mode == "profile":
        save(DEST / "scores.csv", scores)
        save(DEST / "changes.csv", changes)
    return rows


if __name__ == "__main__":
    logging.disable(logging.WARNING)
    DEST.mkdir(exist_ok=True)
    sessions, signals = inputs()
    annotate(sessions, signals)
    TESTS.extend(EXTRA)
    # Exploratory combinations chosen after the individual experiments.
    TESTS.extend(
        [
            "mom_normal_15+pm_normal_15",
            "mom_normal_15+pm_confirmed_15",
            "mom_all_12+pm_normal_15",
            "mom_strong_12+pm_strong_15",
        ]
    )
    matched = {(e["at"], e["name"]) for e in signals if e["has_chain"]}
    scores, changes, baseline = [], [], []
    original = x.b.contracts
    with x.engine(sessions):
        for label in TESTS:
            rows = run(label, "profile")
            if label == "base":
                baseline = rows
                assert len(rows) == 190 and score(rows)["net"] == 91052.42

        # Screen on earlier-period performance only before testing combined changes.
        def early(label):
            return next(
                r
                for r in scores
                if r["test"] == label
                and r["period"] == "early"
                and r["strategy"] == "ALL"
            )

        ref = early("base")
        eligible = [
            k
            for k in EXTRA
            if early(k)["entries"] > ref["entries"]
            and early(k)["avg"] >= ref["avg"]
            and early(k)["drawdown"] >= ref["drawdown"]
        ]
        best = []
        for prefix in ("mom", "ema", "pm"):
            options = [k for k in eligible if k.startswith(prefix)]
            if options:
                best.append(max(options, key=lambda k: early(k)["entries"]))
        print("early picks", best, flush=True)
        if len(best) > 1 and "+".join(best) not in TESTS:
            TESTS.append("+".join(best))
            run(TESTS[-1], "profile")
        save(DEST / "scores.csv", scores)
        save(DEST / "changes.csv", changes)
        for mode in list(x.MODES)[1:]:
            for label in TESTS:
                run(label, mode)
            save(DEST / "scores.csv", scores)
