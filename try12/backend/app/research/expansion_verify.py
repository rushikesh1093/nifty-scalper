"""Independently reconcile results for the selected pair with no exit/evidence cache."""

import csv
import logging
from collections import Counter
from datetime import date
from unittest.mock import patch

from app.research.expansion80 import OUT, b, f, read_data, run, save, stats
from app.research.expansion_hold import candidates
from app.research.quant_excursions import SPLIT
from app.services.trading import fills


def reconcile(rows):
    p = b.budget_params(80000)
    days = Counter()
    balance = Counter()
    for row in rows:
        d = row["trading_day"]
        days[d] += 1
        assert days[d] <= 2 and row["qty"] == 65 and row["buy"] * 65 <= 32000
        assert row["planned"] <= min(1600, round(2400 + balance[d], 2))
        assert row["gross"] == round((row["sell"] - row["buy"]) * 65, 2)
        assert row["brokerage"] == 40
        assert row["statutory"] == fills.statutory_charges(
            row["buy"] * 65, row["sell"] * 65, 40, p
        )
        assert row["net"] == round(row["gross"] - 40 - row["statutory"], 2)
        balance[d] += row["net"]


def main():
    logging.disable(logging.WARNING)
    sessions, signals = read_data()
    with (OUT / "duration-trades.csv").open() as src:
        table = list(csv.DictReader(src))
    index = b.eight_strategy.BarIndex(
        [bar for s, _ in sessions.values() for bar in s.candles]
    )
    books = {}
    with patch.object(b.strategies, "resample", index):
        for name in ("active", "ema1_90"):
            rows, _ = run(sessions, signals, "full", **candidates()[name])
            reconcile(rows)
            ref = [t for t in table if t["phase"] == "full" and t["variant"] == name]
            assert len(rows) == len(ref)
            for row, saved in zip(rows, ref):
                assert all(
                    str(row[k]) == saved[k]
                    for k in (
                        "at",
                        "strategy",
                        "strike",
                        "buy",
                        "sell",
                        "exit_time",
                        "exit_reason",
                        "net",
                    )
                )
            books[name] = rows
            print(name, stats(rows), flush=True)
    ref = books["active"]
    selected = books["ema1_90"]
    print(f.compare(selected, ref, list(sessions)), flush=True)
    original = {f.key(r): r for r in ref}
    selected_keys = set(map(f.key, selected))
    ledger = []
    for t in selected:
        prev = original.get(f.key(t))
        ledger.append(
            dict(
                **t,
                original_net=prev["net"] if prev else None,
                delta=round(t["net"] - (prev["net"] if prev else 0), 2),
            )
        )
    save(OUT / "candidate.csv", ledger)
    save(OUT / "displaced.csv", [r for r in ref if f.key(r) not in selected_keys])
    split = []
    for name, rows in books.items():
        for start, end in (
            ("2023-10-23", "2024-10-23"),
            ("2024-10-23", SPLIT),
            (SPLIT, "2026-12-12"),
        ):
            block = [t for t in rows if start <= t["trading_day"] < end]
            split.append(
                dict(variant=name, start=start, until_exclusive=end, **stats(block))
            )
    save(OUT / "periods.csv", split)
    rolling = []
    for i in range(len(sessions) - 124):
        dates = list(sessions)[i : i + 125]
        result = {"start": str(dates[0]), "end": str(dates[-1])}
        for name, rows in books.items():
            data = stats(
                [
                    r
                    for r in rows
                    if dates[0] <= date.fromisoformat(r["trading_day"]) <= dates[-1]
                ]
            )
            result.update(
                {name + "_" + k: data[k] for k in ("entries", "net", "drawdown")}
            )
        rolling.append(result)
    save(OUT / "rolling.csv", rolling)
    print(
        "125 session windows",
        len(rolling),
        "better profit and drawdown",
        sum(
            r["ema1_90_net"] >= r["active_net"]
            and r["ema1_90_drawdown"] >= r["active_drawdown"]
            for r in rolling
        ),
    )


if __name__ == "__main__":
    main()
