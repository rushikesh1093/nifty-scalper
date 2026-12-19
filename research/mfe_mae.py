"""MFE / MAE (in R, from entry to 14:45, ignoring the rule's own exits) of the five
live strategies' trades on fresh NIFTY spot. Reuses protocol4_screen.py.
usage (from try12/backend): python -B ../../research/mfe_mae.py ../../research/nifty_history.db"""
import statistics as st
import sys
from datetime import datetime, time as T

src = open(__file__.replace("mfe_mae.py", "protocol4_screen.py"), encoding="utf-8").read()
g = {"__name__": "lib", "__file__": __file__}
exec(src.split("def ci(rs")[0], g)
bars, per_day, FRESH_END = g["bars"], g["per_day"], g["FRESH_END"]
captured = []


def probe(i0, side, entry, stop, exit_t, **kw):
    risk = abs(entry - stop)
    day = bars[i0][0].date()
    fav = adv = 0.0
    for i in range(i0 + 1, len(bars)):
        t, o, h, l, c = bars[i]
        if t.date() != day or t.time() >= T(14, 45):
            break
        fav = max(fav, side * ((h if side > 0 else l) - entry))
        adv = max(adv, -side * ((l if side > 0 else h) - entry))
    captured.append((day, fav / risk if risk else 0, adv / risk if risk else 0))
    return 0.0


g["walk"] = probe
for name, fn in [r for r in g["RULES"] if r[0].endswith("live")]:
    captured.clear()
    fn()
    rows = [(f, a) for d, f, a in captured if d <= FRESH_END]
    mfe = [f for f, a in rows]; mae = [a for f, a in rows]
    first = sum(1 for f, a in rows if f >= 1) / len(rows)
    print(f"{name:9} n={len(rows):4}  MFE median {st.median(mfe):.2f}R  MAE median {st.median(mae):.2f}R  "
          f"reached +1R {first:.0%}  +2R {sum(f >= 2 for f in mfe) / len(rows):.0%}  "
          f"went to -1R {sum(a >= 1 for a in mae) / len(rows):.0%}")
