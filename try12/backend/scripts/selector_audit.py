"""Offline reconciliation, stress tests and entry-quote coverage for Strategy Lab."""

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from unittest.mock import patch

from scripts import strategy_lab as lab


def main(experiment="selector"):
    lab.isolate()
    from app.research import pm_second as pm
    from app.research.frequency80 import cached_evidence
    from app.research.quant_excursions import ARCHIVES

    sessions, signals = lab.archive()
    b = pm.x.b
    folder = lab.OUT / experiment
    folder.mkdir(exist_ok=True, parents=True)
    q = lab.Study(experiment=experiment)
    index = b.eight_strategy.BarIndex(
        [bar for s, _ in sessions.values() for bar in s.candles]
    )
    scores = []
    changes = []
    validation = []
    quotes = {}
    for path in ARCHIVES:
        if not path.is_file():
            continue
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            for minute, exp, k, kind, *fields in db.execute(
                "select minute,expiry,strike,opt,ltp,bid,ask,oi,volume_cum from opt_min where underlying='NIFTY'"
            ):
                quotes[minute, exp, k, kind] = fields
    with (
        patch.object(b.strategies, "resample", index),
        patch.object(b, "evaluate", cached_evidence()),
    ):
        for mode in [
            "profile",
            "double_spread",
            "low_IV",
            "high_IV",
            "complete_sessions",
        ]:
            sample = [
                e
                for e in signals
                if mode != "complete_sessions"
                or not sessions[datetime.fromisoformat(e["at"]).date()][
                    0
                ].missing_minutes
            ]
            for book in ("current", "trial"):
                for variant in (
                    ("baseline", experiment)
                    if experiment != "selector"
                    else ("baseline", "expanded", "intelligent")
                ):
                    result = lab.modeled(
                        q, book, variant, 80000, sessions, sample, mode
                    )
                    rows = result["rows"]
                    data = {(t["at"], t["strategy"]): t for t in rows}
                    if variant == "baseline":
                        ref = data
                    key = {"mode": mode, "book": book, "variant": variant}
                    for period, subset in [
                        ("full", rows),
                        ("early", [r for r in rows if r["trading_day"] < pm.SPLIT]),
                        ("later", [r for r in rows if r["trading_day"] >= pm.SPLIT]),
                    ]:
                        scores.append({**key, "period": period, **lab.summary(subset)})
                    print(key, lab.summary(rows), flush=True)
                    if mode == "profile":
                        pm.save(
                            folder / f"{book}-{variant}.csv",
                            [
                                {
                                    k: v
                                    for k, v in t.items()
                                    if k not in ("choices", "path")
                                }
                                for t in rows
                            ],
                        )
                        for k in sorted(ref.keys() | data.keys()):
                            a = ref.get(k)
                            t = data.get(k)
                            if (
                                a is not None
                                and t is not None
                                and all(
                                    a[x] == t[x] for x in ("strike", "expiry", "net")
                                )
                            ):
                                continue
                            changes.append(
                                {
                                    **key,
                                    "at": k[0],
                                    "strategy": k[1],
                                    "action": "added"
                                    if not a
                                    else "displaced"
                                    if not t
                                    else "changed",
                                    "difference": round(
                                        (t or {}).get("net", 0)
                                        - (a or {}).get("net", 0),
                                        2,
                                    ),
                                }
                            )
                        for t in rows:
                            dt = datetime.fromisoformat(t["at"])
                            minute = (dt - timedelta(minutes=1)).isoformat()[:16]
                            record = quotes.get(
                                (minute, t["expiry"], t["strike"], t["kind"])
                            )
                            if record:
                                _ltp, bid, ask, oi, volume = record
                                validation.append(
                                    {
                                        **key,
                                        "at": t["at"],
                                        "strike": t["strike"],
                                        "expiry": t["expiry"],
                                        "kind": t["kind"],
                                        "model": t["buy"],
                                        "ask": ask,
                                        "bid": bid,
                                        "oi": oi,
                                        "volume": volume,
                                        "valid": bool(
                                            bid
                                            and ask
                                            and ask >= bid > 0
                                            and (oi or 0) >= 50000
                                            and (volume or 0) >= 1000
                                            and (ask - bid) * 200 / (ask + bid) <= 3
                                        ),
                                    }
                                )
                    pm.save(folder / "summary.csv", scores)
                    pm.save(folder / "changes.csv", changes)
                    pm.save(folder / "quotes.csv", validation)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--experiment",
        choices=["selector", "fallback", "momentum_fallback"],
        default="selector",
    )
    main(parser.parse_args().experiment)
