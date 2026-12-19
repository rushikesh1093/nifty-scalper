"""Offline paired comparison using the frozen research inputs and exported December bars."""

import json
import logging
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from app.research import expansion_signals as gen
from app.research.quality80 import (
    CFG,
    PM,
    SPLIT,
    annotate,
    events,
    inputs,
    replay,
    save,
    x,
)
from app.research.quality80_verify import CANDIDATE, read

ROOT = Path(__file__).resolve().parents[2] / "logs"
OUT = ROOT / "pm_second"


def extend(sessions, signals):
    days = defaultdict(list)
    vix = {}
    for r in json.loads((ROOT / "pm-second-bars.json").read_text()):
        at = datetime.fromisoformat(r.pop("ts")).replace(tzinfo=x.b.data.IST)
        if at.weekday() > 4:
            continue
        if r.pop("token") == "26017":
            vix[at] = r["close"]
        else:
            days[at.date()].append(dict(r, timestamp=at))
    last, prior = sessions[max(sessions)]
    tail = (prior + last.candles)[-500:]
    extra = {}
    for day, bars in sorted(days.items()):
        assert len(bars) == 375 and day > max(sessions)
        extra[day] = (x.b.data.Session(day, bars, missing_minutes=0), tail)
        tail = (tail + bars)[-500:]
    sessions.update(extra)
    index = x.b.eight_strategy.BarIndex(
        [b for s, _ in sessions.values() for b in s.candles]
    )
    with patch.object(x.b.strategies, "resample", index):
        added = [
            e
            for e in gen.collect(extra)
            if e["name"] in (gen.MOM, PM)
            or (e["name"] == gen.EMA and e["minutes"] == 15)
        ]
    for e in added:
        e.update(
            vix=vix.get(e["at"] - gen.ONE), has_chain=False, at=e["at"].isoformat()
        )
    for e, today, _, entry in gen.base.screen(sessions, added):
        # A truncated trading calendar otherwise invents a Friday expiry.
        if e["at"].startswith("2026-12-16"):
            e["expiry"] = date(2026, 12, 22)  # nearest listed expiry in opt_min
        e["opening"] = entry["open"]
        for n in (5, 10, 15):
            e[f"low{n}"] = min(c["low"] for c in today[-n:])
            e[f"high{n}"] = max(c["high"] for c in today[-n:])
    signals.extend(added)
    print(
        "Additional setups",
        [(e["at"], e["name"], e["skip"]) for e in added],
        flush=True,
    )


def stats(rows):
    s = x.stats(rows)
    s["drawdown"] = abs(s["drawdown"])
    s["mean"] = round(s["net"] / max(1, len(rows)), 2)
    s["active_days"] = len({r["trading_day"] for r in rows})
    s["two_trade_days"] = len(rows) - s["active_days"]
    return s


def check(rows):
    days = defaultdict(list)
    for r in rows:
        prior = days[r["trading_day"]]
        if r["strategy"] == PM:
            assert r["planned"] <= 1200 and all(t["strategy"] != PM for t in prior)
        if prior:
            prev = prior[0]
            gap = (
                datetime.fromisoformat(r["at"])
                - datetime.fromisoformat(
                    prev["trading_day"] + "T" + prev["exit_time"] + "+05:30"
                )
            ).seconds // 60
            assert r["entry_time"] > prev["exit_time"] and (
                prev["net"] >= 0 or gap >= 15
            )
        prior.append(r)


def main():
    logging.disable(logging.WARNING)
    OUT.mkdir(exist_ok=True)
    sessions, signals = inputs()
    extend(sessions, signals)
    annotate(sessions, signals)
    print(
        "Sessions",
        min(sessions),
        max(sessions),
        len(sessions),
        sum(not s.missing_minutes for s, _ in sessions.values()),
        flush=True,
    )
    scores = []
    changes = []
    with x.engine(sessions):
        for mode in x.MODES:
            for book, label in [("current", "base"), ("trial", CANDIDATE)]:
                for rule in ("existing", "second"):
                    es = events(
                        signals,
                        label.split("+") + (["pm_second"] if rule == "second" else []),
                    )
                    assert all(e["once"] for e in es if e["name"] == PM)
                    if mode == "complete_sessions":
                        es = [
                            e
                            for e in es
                            if not sessions[datetime.fromisoformat(e["at"]).date()][
                                0
                            ].missing_minutes
                        ]
                    rows, log = replay(es, sessions, CFG, mode)
                    check(rows)
                    if mode == "profile":
                        if rule == "existing":
                            old = read(label)
                            original = [
                                r for r in rows if r["trading_day"] <= "2026-12-11"
                            ]
                            assert len(original) == len(old), (len(original), len(old))
                            assert all(
                                str(a[k]) == b[k]
                                for a, b in zip(original, old)
                                for k in (
                                    "at",
                                    "strategy",
                                    "net",
                                    "strike",
                                    "exit_time",
                                )
                            )
                        save(OUT / f"{book}-{rule}.csv", rows)
                        save(OUT / f"{book}-{rule}-decisions.csv", log)
                    keys = {(r["at"], r["strategy"]): r for r in rows}
                    if rule == "existing":
                        ref = keys
                    else:
                        assert all(
                            keys[k]["net"] == ref[k]["net"]
                            for k in keys.keys() & ref.keys()
                        )
                        for action, a, b in [
                            ("added", keys, ref),
                            ("displaced", ref, keys),
                        ]:
                            for k in sorted(a.keys() - b.keys()):
                                changes.append(dict(book=book, action=action, **a[k]))
                    for period, subset in [
                        ("all", rows),
                        ("recent", [r for r in rows if r["trading_day"] >= SPLIT]),
                        ("afternoon", [r for r in rows if r["strategy"] == PM]),
                    ]:
                        scores.append(
                            dict(
                                mode=mode,
                                book=book,
                                rule=rule,
                                period=period,
                                **stats(subset),
                            )
                        )
                    print(mode, book, rule, stats(rows), flush=True)
                    save(OUT / "summary.csv", scores)
                    save(OUT / "changes.csv", changes)


if __name__ == "__main__":
    main()
