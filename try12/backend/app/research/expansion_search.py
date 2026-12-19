"""Screen strategy changes on early sessions and test shared-capital portfolios."""

import json
import logging

from app.research.expansion80 import MODES, OUT, PAUSED, audit, engine, read_data


def candidates():
    configs = {"active": {}}
    for title, flags in [
        ("midday", {}),
        ("morning", {"mom": "normal"}),
        ("late", {"mom": "late"}),
        ("extended", {"mom": "both"}),
        ("extended2R", {"mom": "both", "target": 2}),
        ("extended3R", {"mom": "both", "target": 3}),
    ]:
        for ema, extra in [
            ("all15", {"afternoon": True}),
            ("swing15", {"afternoon": True, "stop": 5}),
            ("morning10", {"ema": (15, 10)}),
            ("all10", {"ema": (15, 10), "afternoon": True}),
            ("morning5", {"ema": (15, 5)}),
            ("swing10", {"ema": (15, 10), "stop": 5}),
        ]:
            label = title + "_" + ema
            configs[label] = dict(**flags, **extra)
            if title != "midday" or ema == "morning5":
                configs[label + "_risk"] = dict(**flags, **extra, risk=True)
    return configs


def shortlist(scores, configs):
    # Target the proportional trade range and require train net and drawdown parity.
    base = scores[0]
    eligible = [
        s
        for s in scores[1:]
        if 116 <= s["entries"] <= 161
        and s["net"] >= base["net"]
        and s["drawdown"] >= base["drawdown"]
        and s["ex_best_day"] > 0
    ]
    quality = lambda s: s["net"] / max(1, abs(s["drawdown"]))
    selected = sorted(eligible, key=quality, reverse=True)[:3]
    if not selected:
        selected = sorted(
            [s for s in scores[1:] if 116 <= s["entries"] <= 161],
            key=quality,
            reverse=True,
        )[:1]
    return {s["variant"]: configs[s["variant"]] for s in selected}


def main():
    logging.disable(logging.WARNING)
    sessions, signals = read_data()
    with engine(sessions):
        configs = candidates()
        training = audit(
            sessions, signals, configs, "training", ("train",), ("profile",)
        )
        chosen = shortlist(training, configs)
        (OUT / "shortlist.json").write_text(json.dumps(chosen, indent=2))
        print("Shortlist", chosen, flush=True)
        combos = {"active": {}, **chosen, **{n: {"others": (n,)} for n in PAUSED}}
        audit(sessions, signals, combos, "validation", ("full", "retest"), MODES)
        audit(sessions, signals, configs, "exploratory", ("full",), ("profile",))


if __name__ == "__main__":
    main()
