"""Test a premium stop adjustment after Momentum earns one initial premium risk."""

import logging
from datetime import date

from app.research.continuation80 import MOM, OUT, SPLIT, Rules, plans, replay, save, x
from app.research.continuation_exit import inputs
from app.research.continuation_risk import variants
from app.research.continuation_verify import SELECTED


def main():
    logging.disable(logging.WARNING)
    sessions, signals = inputs()
    scores = []
    with x.engine(sessions):
        for label, cfg in (
            ("baseline", Rules()),
            ("candidate", dict(variants())[SELECTED]),
        ):
            for lock in (None, 0, 0.5):
                events = plans(signals, cfg)
                for e in events:
                    if e["name"] == MOM:
                        e["lock_r"] = lock
                for mode in x.MODES:
                    subset = events
                    if mode == "complete_sessions":
                        subset = [
                            e
                            for e in events
                            if not sessions[date.fromisoformat(e["at"][:10])][
                                0
                            ].missing_minutes
                        ]
                    rows, _ = replay(subset, sessions, cfg, mode)
                    if lock == 0 and mode == "profile":
                        save(OUT / f"{label}-protected.csv", rows)
                    for period, sample in (
                        ("full", rows),
                        ("recent", [r for r in rows if r["trading_day"] >= SPLIT]),
                    ):
                        scores.append(
                            {
                                "portfolio": label,
                                "lock": lock,
                                "mode": mode,
                                "period": period,
                                **x.stats(sample),
                            }
                        )
                    print(
                        label,
                        lock,
                        mode,
                        len(rows),
                        scores[-2]["net"],
                        scores[-2]["drawdown"],
                        scores[-1]["net"],
                        flush=True,
                    )
    save(OUT / "protection.csv", scores)


if __name__ == "__main__":
    main()
