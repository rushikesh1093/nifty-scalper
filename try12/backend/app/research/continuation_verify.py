"""Recheck the selected rules against the paper evidence service and uncached exits."""

import csv
import json
import logging
from collections import Counter
from datetime import date
from unittest.mock import patch

from app.research import pair80
from app.research.continuation80 import (
    MID,
    OUT,
    PM,
    SPLIT,
    Rules,
    plans,
    replay,
    save,
    x,
)
from app.research.continuation_exit import inputs
from app.research.continuation_risk import FOLDER, variants
from app.research.frequency80 import compare, key


def reference(sessions):
    """Regenerate the pre-existing strategy pair without overwriting the old study."""
    rules = json.loads((pair80.OUT / "followup.json").read_text())
    events = list(pair80.apply(pair80.configured(sessions), rules))
    result = []
    with x.engine(sessions):
        for mode, (scale, width) in x.MODES.items():
            subset = [
                e
                for e in events
                if mode != "complete_sessions"
                or not sessions[date.fromisoformat(e["at"][:10])][0].missing_minutes
            ]
            for phase in ("full", "retest"):
                book = (
                    subset
                    if phase == "full"
                    else [e for e in subset if e["at"][:10] >= SPLIT]
                )
                rows, _ = x.b.run(book, sessions, 80000, mode, scale, width)
                result.extend(dict(t, version="followup", phase=phase) for t in rows)
    save(OUT / "reference.csv", result)


SELECTED = "split-quiet-1200-sl0.2-firstTrue"


def verify(rows, events, folder, label):
    with (folder / "trades.csv").open() as src:
        saved = [
            r
            for r in csv.DictReader(src)
            if r["phase"] == "full" and r["variant"] == label
        ]
    assert len(rows) == len(saved)
    signals = {(e["name"], e["at"]): e for e in events}
    days = Counter()
    chain = 0
    for r, s in zip(rows, saved):
        assert all(
            str(r[k]) == s[k]
            for k in (
                "at",
                "strategy",
                "expiry",
                "strike",
                "qty",
                "buy",
                "stop",
                "sell",
                "exit_time",
                "exit_reason",
                "net",
            )
        )
        event = signals[key(r)]
        chain += event["has_chain"]
        if r["strategy"] == PM:
            assert days[r["trading_day"]] == 0 and r["planned"] <= 1200
            assert event["vol"] in ("LOW", "NORMAL")
        days[r["trading_day"]] += 1
    return {
        "days": len(days),
        "chain_minutes": chain,
        "max_planned": max(t["planned"] for t in rows),
        "worst_trade": min(t["net"] for t in rows),
    }


def main():
    logging.disable(logging.WARNING)
    sessions, signals = inputs()
    reference(sessions)
    cfg = dict(variants())[SELECTED]
    books = {}
    details = {}
    period = []
    index = x.b.eight_strategy.BarIndex(
        [c for s, _ in sessions.values() for c in s.candles]
    )
    with patch.object(x.b.strategies, "resample", index):
        for name, rule, folder in (("baseline", Rules(), OUT), (SELECTED, cfg, FOLDER)):
            events = plans(signals, rule)
            rows, _ = replay(events, sessions, rule)
            details[name] = verify(rows, events, folder, name)
            books[name] = rows
            for start, end in (
                ("2023-10-23", MID),
                (MID, SPLIT),
                (SPLIT, "2026-12-12"),
            ):
                block = [r for r in rows if start <= r["trading_day"] < end]
                period.append(
                    dict(variant=name, start=start, end_exclusive=end, **x.stats(block))
                )
            print(name, x.stats(rows), details[name], flush=True)
    save(OUT / "periods.csv", period)
    save(OUT / "candidate.csv", books[SELECTED])
    details["change"] = compare(books[SELECTED], books["baseline"], list(sessions))
    dates = list(sessions)
    scores = []
    for i in range(len(dates) - 124):
        d1, d2 = map(str, (dates[i], dates[i + 124]))
        result = {"start": d1, "end": d2}
        for name, rows in books.items():
            info = x.stats([t for t in rows if d1 <= t["trading_day"] <= d2])
            result.update(
                {name + "_" + k: info[k] for k in ("entries", "net", "drawdown")}
            )
        scores.append(result)
    save(OUT / "rolling.csv", scores)
    details["rolling_passes"] = sum(
        r[SELECTED + "_net"] >= r["baseline_net"]
        and r[SELECTED + "_drawdown"] >= r["baseline_drawdown"]
        for r in scores
    )
    (OUT / "audit.json").write_text(json.dumps(details, indent=2))
    print(details, flush=True)


if __name__ == "__main__":
    main()
