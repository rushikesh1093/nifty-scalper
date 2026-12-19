"""Exploratory strike ranking and exits. Preserve all account limits."""

import json
import logging

from app.research.expansion80 import EMA, MODES, MOM, OUT, audit, engine, read_data


def variants():
    configs = {"active": {}}
    for title, options in [
        ("fallback", {"extra": True}),
        ("cheaper1", {"cheaper": 1}),
        ("cheaper2", {"cheaper": 2}),
        ("ema2", {"cheaper": 2, "scope": (EMA,)}),
        ("mom2", {"cheaper": 2, "scope": (MOM,)}),
    ]:
        for window, minutes in [("all15", None), ("stop5", 5), ("stop10", 10)]:
            for target in (2.5, 3, 3.5):
                configs[f"{title}_{window}_{target}"] = dict(
                    afternoon=True, stop=minutes, target=target, **options
                )
    return configs


def main():
    logging.disable(logging.WARNING)
    sessions, signals = read_data()
    configs = variants()
    with engine(sessions):
        early = audit(
            sessions, signals, configs, "cost-train", ("train",), ("profile",)
        )
        ref = early[0]
        selected = [
            s
            for s in early[1:]
            if 116 <= s["entries"] <= 161
            and s["net"] >= ref["net"]
            and s["drawdown"] >= ref["drawdown"]
        ]
        shortlist = sorted(
            selected, key=lambda s: s["net"] / abs(s["drawdown"]), reverse=True
        )[:3]
        (OUT / "cost-picks.json").write_text(json.dumps(shortlist, indent=2))
        full = audit(sessions, signals, configs, "cost-all", ("full",), ("profile",))
        winners = [
            s
            for s in full
            if 180 <= s["entries"] <= 250
            and s["net"] >= full[0]["net"]
            and s["drawdown"] >= full[0]["drawdown"]
        ]
        choices = {
            "active": {},
            **{s["variant"]: configs[s["variant"]] for s in shortlist + winners},
        }
        print("Testing", list(choices), flush=True)
        audit(sessions, signals, choices, "cost-check", ("full", "retest"), MODES)


if __name__ == "__main__":
    main()
