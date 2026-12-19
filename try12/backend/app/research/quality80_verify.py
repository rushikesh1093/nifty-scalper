"""Check saved candidates without the exit cache and estimate incremental uncertainty."""

import csv
import logging
from collections import Counter
from unittest.mock import patch

import numpy as np

from app.research.quality80 import (
    CFG,
    DEST,
    PM,
    annotate,
    events,
    inputs,
    replay,
    save,
    x,
)

CANDIDATE = "mom_normal_15+pm_normal_15"


def read(name):
    with (DEST / f"{name}.csv").open(encoding="utf8") as src:
        return list(csv.DictReader(src))


def main():
    logging.disable(logging.WARNING)
    sessions, signals = inputs()
    annotate(sessions, signals)
    index = x.b.eight_strategy.BarIndex(
        [b for s, _ in sessions.values() for b in s.candles]
    )
    books = {}
    with patch.object(x.b.strategies, "resample", index):
        for label in ("base", CANDIDATE):
            book, _ = replay(events(signals, label.split("+")), sessions, CFG)
            assert len(book) == len(read(label))
            for r, old in zip(book, read(label)):
                assert all(
                    str(r[k]) == old[k]
                    for k in (
                        "strategy",
                        "at",
                        "strike",
                        "buy",
                        "stop",
                        "sell",
                        "net",
                        "exit_time",
                    )
                )
                if r["strategy"] == PM:
                    assert r["planned"] <= 1200
            books[label] = {(r["at"], r["strategy"]): r for r in book}
            assert len(books[label]) == len(book)
    base, new = books.values()
    decisions = {(r["at"], r["strategy"]): r["result"] for r in read("decisions")}
    assert all(base[k]["net"] == new[k]["net"] for k in base.keys() & new.keys())
    changed = []
    for key in sorted(base.keys() ^ new.keys()):
        row = new.get(key) or base[key]
        if key in new:
            assert decisions[key] in ("SIZED_TO_ZERO", "STRATEGY_RISK_LIMIT")
        changed.append(
            dict(
                change="added" if key in new else "displaced",
                prior=decisions[key],
                **row,
            )
        )
    save(DEST / "incremental.csv", changed)
    pnl = Counter({str(d)[:7]: 0.0 for d in sessions})
    for row in changed:
        pnl[row["at"][:7]] += row["net"] * (1 if row["change"] == "added" else -1)
    rng = np.random.default_rng(80)
    values = np.array(list(pnl.values()))
    boot = rng.choice(values, (20000, len(values)), replace=True).mean(axis=1)
    print(
        len(values),
        sum(values > 0),
        sum(values < 0),
        values.mean(),
        np.quantile(boot, [0.025, 0.975]),
    )
    save(
        DEST / "months.csv",
        [{"month": k, "increment": round(v, 2)} for k, v in pnl.items()],
    )
    scores = {
        (r["test"], r["mode"]): r
        for r in read("scores")
        if r["period"] == "full" and r["strategy"] == "ALL"
    }
    passed = []
    for label, mode in scores:
        if mode != "profile":
            continue
        if (
            all(
                float(scores[label, m][k]) >= float(scores["base", m][k])
                for m in x.MODES
                for k in ("drawdown", "net", "avg")
            )
            and int(scores[label, mode]["entries"]) > 190
        ):
            passed.append(label)
    print("stress passes", passed)
    print(
        "sessions",
        len(sessions),
        sum(not s.missing_minutes for s, _ in sessions.values()),
    )


if __name__ == "__main__":
    main()
