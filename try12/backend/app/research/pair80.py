"""Fixed ₹80k portfolio. Reuse historical parent signals and the production option gates."""

import json
import logging
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from unittest.mock import patch

from app.research import budget_model as b
from app.research import metrics
from app.research import quant_review as qr
from app.research.budget_history import ONE, ROOT, candidates
from app.research.eight_review import save
from app.research.pair_rules import EMA, RULES, TRAILS, revised
from app.research.quant_excursions import LAST, SPLIT, load
from app.runtime.context import using

CAPITAL = 80000
OUT = ROOT / "pair80"
CURRENT = dict.fromkeys(b.STRATEGIES, "current")


def configured(sessions):
    """Reconstruct a signal-close plan before re-anchoring to the next open."""
    events = json.loads((ROOT / "capital/signals.json").read_text())
    for e, today, history, entry in screen(sessions, events):
        parent = b.xp.ExitPlan.from_dict(e["plan"])
        parent.spot_entry = e["spot"]
        e["variants"] = {"current": e["plan"]}
        for label in RULES[e["name"]] + (TRAILS if e["name"] == EMA else ()):
            plan = revised(parent, label, today, history)
            filled = plan.at_fill(entry["open"]) if plan else None
            if filled:
                e["variants"][label] = filled.to_dict()
    return events


def screen(sessions, events):
    """Apply the common calendar, volatility and ATR checks to causal entry plans."""
    p = b.budget_params(CAPITAL)
    days = sorted(sessions)
    expiries = sorted(b.data.expiry_days(days))
    while expiries[-1] < days[-1] + timedelta(days=14):
        expiries.append(expiries[-1] + timedelta(days=7))
    for e in events:
        at = datetime.fromisoformat(e["at"])
        session, tail = sessions[at.date()]
        today = session.candles[: e["idx"]]
        entry = session.candles[e["idx"]]
        assert entry["timestamp"] == at == today[-1]["timestamp"] + ONE
        assert today[-1]["close"] == e["spot"]
        history = (tail + today)[-500:]
        e["expiry"] = b.choose_expiry(
            expiries, today=at.date(), now_t=at.time(), underlying="NIFTY", tp=p
        ).expiry
        e["skip"] = None
        if not e["expiry"]:
            e["skip"] = "NO_EXPIRY"
        elif not e["vix"] or not b.VIX_MIN <= e["vix"] <= b.VIX_MAX:
            e["skip"] = "VIX"
        elif (
            b.atr(*[[bar[k] for bar in today] for k in ("high", "low", "close")])[-1]
            < b.ATR_MIN_NIFTY
        ):
            e["skip"] = "ATR"
        elif (
            e["name"] == b.STRATEGIES[0] and b.classify_v2(today, history).vol == "LOW"
        ):
            e["skip"] = "LOW_VOL"
        yield e, today, history, entry


def apply(events, rules):
    for e in events:
        rule = rules[e["name"]]
        if rule in e["variants"]:
            yield dict(e, rule=rule, plan=e["variants"][rule])


def stats(rows):
    net = [t["net"] for t in rows if "net" in t]
    daily = defaultdict(float)
    for t in rows:
        if "net" in t:
            daily[t["trading_day"]] += t["net"]
    low, high = metrics.cluster_bootstrap_mean(
        net, [r["trading_day"] for r in rows if "net" in r]
    )
    return {
        "entries": len(rows),
        "priced": len(net),
        "days": len(daily),
        "wins": sum(x > 0 for x in net),
        "gross": round(sum(t.get("gross", 0) for t in rows), 2),
        "brokerage": round(sum(t.get("brokerage", 0) for t in rows), 2),
        "statutory": round(sum(t.get("statutory", 0) for t in rows), 2),
        "execution_cost": round(
            sum(t.get("spread_slippage", t.get("spread_slip", 0)) for t in rows), 2
        ),
        "net": round(sum(net), 2),
        "drawdown": metrics.max_drawdown(net),
        "ex_best_day": round(sum(net) - max(daily.values(), default=0), 2),
        "mean_ci_low": low,
        "mean_ci_high": high,
    }


def fit(events, sessions, search=RULES):
    scores, chosen = [], {}
    for name in search:
        train = [e for e in events if e["at"][:10] < SPLIT and e["name"] == name]
        contenders = []
        for label in ("current", *search[name]):
            subset = list(apply(train, {name: label}))
            rows, _ = b.run(
                subset, sessions, CAPITAL, "VIX", 1, 0.0025, diagnostic=True
            )
            summary = stats(rows)
            scores.append(
                dict(strategy=name, rule=label, signals=len(subset), **summary)
            )
            # Penalize dependence on one big day. Compare challengers even if all are negative.
            if label != "current" and summary["days"] >= 20:
                contenders.append((summary["ex_best_day"], label))
        chosen[name] = max(contenders)[1] if contenders else "current"
    return chosen, scores


def recorded(events, sessions, quotes):
    p = b.budget_params(CAPITAL)
    clock = b.ReplayClock(events[0]["at"])
    books = []
    with using(b.sim.research_context(clock, p)):
        for e in events:
            clock.set(e["at"] + timedelta(seconds=2))
            s, tail = sessions[e["at"].date()]
            if e["skip"]:
                reason, options = e["skip"], []
            else:
                reason, options = qr.price_event(e, s, p, quotes, "archive", tail)
            books.append((e, reason, options))
        return qr.replay(books, p, "profile", {})


def export_minutes(sessions, windows, quotes):
    """Minute-close observations for an isolated runner test. Keep missing quotes explicit."""
    result = {}
    for w in windows:
        if not w["chain"]:
            continue
        at = w["at"]
        session, _ = sessions[at.date()]
        bars = []
        for bar in session.candles[w["idx"] :]:
            stamp = bar["timestamp"]
            if stamp.time() >= b.sim.SQUARE_OFF:
                break
            chain = quotes.get(stamp.isoformat()[:16], {})
            marks = {k: v[3:6] + (v[-1],) for k, v in chain.items() if k in w["chain"]}
            bars.append(dict(bar, timestamp=stamp.isoformat(), marks=marks))
        result[at.isoformat()] = bars
    (OUT / "minutes.json").write_text(json.dumps(result, default=float))


def main():
    logging.disable(logging.WARNING)
    OUT.mkdir(exist_ok=True)
    sessions = {d: v for d, v in load().items() if str(d) <= LAST}
    print("Sessions", len(sessions), flush=True)
    events = configured(sessions)
    index = b.eight_strategy.BarIndex(
        [c for s, _ in sessions.values() for c in s.candles]
    )
    totals, trades, log = [], [], []
    with patch.object(b.strategies, "resample", index):
        chosen, training = fit(events, sessions)
        save(OUT / "training.csv", training)
        frozen = OUT / "rules.json"
        if frozen.exists() and chosen != json.loads(frozen.read_text()):
            raise ValueError("Training selection changed")
        if not frozen.exists():
            frozen.write_text(json.dumps(chosen, indent=2))
        print("Frozen", chosen, flush=True)
        extra, scores = fit(events, sessions, {EMA: TRAILS})
        followup = {**chosen, **extra}
        save(OUT / "followup-training.csv", scores)
        lock = OUT / "followup.json"
        if lock.exists() and followup != json.loads(lock.read_text()):
            raise ValueError("Follow-up selection changed")
        if not lock.exists():
            lock.write_text(json.dumps(followup, indent=2))
        windows = [dict(e, at=datetime.fromisoformat(e["at"])) for e in events]
        quotes = qr.inputs(windows)
        export_minutes(sessions, windows, quotes)
        # Regenerate through the strategy classes and verify the research plans before scoring.
        actual = candidates(
            [s for s, _ in sessions.values()],
            profile=b.budget_params(CAPITAL, pair_confirmation=True),
        )
        expected = list(apply(events, followup))

        def shape(e):
            return e["name"], e["at"], e["spot"], e["plan"]

        if list(map(shape, actual)) != list(map(shape, expected)):
            mismatched = [
                (r["name"], r["at"])
                for r in actual
                if shape(r) not in list(map(shape, expected))
            ]
            raise RuntimeError(
                f"Entry plan mismatch {len(actual)} vs {len(expected)} {mismatched[:4]}"
            )
        print("Verified strategy plans", len(actual), flush=True)
        for version, rules in [
            ("original", CURRENT),
            ("revised", chosen),
            ("followup", followup),
        ]:
            full = list(apply(events, rules))
            later = [e for e in full if e["at"][:10] >= SPLIT]
            for phase, subset in [("full", full), ("retest", later)]:
                for scenario, scale, width, diagnostic in [
                    ("profile", 1, 0.0025, False),
                    ("diagnostic", 1, 0.0025, True),
                    ("complete_sessions", 1, 0.0025, False),
                    ("double_spread", 1, 0.005, False),
                    ("low_IV", 0.85, 0.0025, False),
                    ("high_IV", 1.15, 0.0025, False),
                    ("recorded", 1, 0, False),
                ]:
                    if scenario == "recorded" and phase == "retest":
                        continue
                    sample = subset
                    if scenario == "complete_sessions":
                        sample = [
                            e
                            for e in subset
                            if not sessions[datetime.fromisoformat(e["at"]).date()][
                                0
                            ].missing_minutes
                        ]
                    if scenario == "recorded":
                        book, dec = recorded(
                            list(apply(windows, rules)), sessions, quotes
                        )
                    else:
                        book, dec = b.run(
                            sample,
                            sessions,
                            CAPITAL,
                            scenario,
                            scale,
                            width,
                            diagnostic=diagnostic,
                        )
                    key = {"version": version, "phase": phase, "scenario": scenario}
                    trades.extend(
                        {
                            "capital": CAPITAL,
                            "qty": 65,
                            "rule": rules[t["strategy"]],
                            **t,
                            **key,
                        }
                        for t in book
                    )
                    log.extend({**r, **key} for r in dec)
                    for name in (*b.STRATEGIES, "PAIR"):
                        rows = [
                            t for t in book if name == "PAIR" or t["strategy"] == name
                        ]
                        summary = stats(rows)
                        totals.append(
                            dict(
                                **key,
                                strategy=name,
                                signals=sum(
                                    name == "PAIR" or e["name"] == name for e in sample
                                ),
                                **summary,
                            )
                        )
                    print(
                        version,
                        phase,
                        scenario,
                        len(book),
                        summary["net"],
                        Counter(r["result"] for r in dec).get("EVIDENCE", 0),
                        flush=True,
                    )
    for label, rows in [("summary", totals), ("trades", trades), ("decisions", log)]:
        save(OUT / (label + ".csv"), rows)


if __name__ == "__main__":
    main()
