"""Runs round 3 of docs/NEW_STRATEGY_PREREGISTRATION.md: volatility-risk-premium and
quiet-open filters on the iron fly, priced with protocol3_screen.py's calibrated model and
protocol7_screen.py's trade().
usage: python -B protocol8_screen.py nifty_history.db live_options.db"""
import math
import random
import statistics as st
from collections import defaultdict
from datetime import time as T

here = __file__.replace("protocol8_screen.py", "")

# protocol 3 (data, expiries, pricing, charges) and protocol 7's trade() in one namespace,
# so HAIRCUT / SLIP set below reach price()
g = {"__name__": "lib", "__file__": here + "protocol3_screen.py"}
exec(open(here + "protocol3_screen.py", encoding="utf-8").read().split("RULES = {")[0], g)
p7 = open(here + "protocol7_screen.py", encoding="utf-8").read()
exec("from datetime import datetime, time as T, timedelta\n"
     + "idx = {d: k for k, d in enumerate(order)}\n"
     + p7[p7.index("def trade("):p7.index("def credit_spread(")], g)
order, spot, vix, at, FRESH_END = g["order"], g["spot"], g["vix"], g["at"], g["FRESH_END"]
trade, fly, is_exp = g["trade"], g["fly"], g["is_exp"]

# ── features: prior sessions only, or minutes before 09:30 ────────────────────
LOOK_RV, LOOK_MED = 10, 60
ret, orng, vrp = {}, {}, {}
for d in order:
    o, c = at(spot, d, T(9, 15)), at(spot, d, T(15, 29))
    ret[d] = math.log(c / o) if o and c else None
    pre = [v for t, v in spot[d].items() if T(9, 15) <= t <= T(9, 29)]
    s0 = at(spot, d, T(9, 30))
    orng[d] = (max(pre) - min(pre)) / s0 if pre and s0 else None
for k, d in enumerate(order):
    past = [ret[x] for x in order[max(0, k - LOOK_RV):k] if ret[x] is not None]
    v0 = at(vix, d, T(9, 30))
    if len(past) == LOOK_RV and v0:
        rv = math.sqrt(sum(r * r for r in past) / len(past))
        vrp[d] = (v0 / 100 / math.sqrt(252)) / rv if rv > 0 else None

flags = {}
for k, d in enumerate(order):
    if k < LOOK_MED or vrp.get(d) is None or orng[d] is None:
        continue
    prev = order[k - LOOK_MED:k]
    pv = [vrp[x] for x in prev if vrp.get(x) is not None]
    po = [orng[x] for x in prev if orng[x] is not None]
    if len(pv) < LOOK_MED // 2 or len(po) < LOOK_MED // 2:
        continue
    flags[d] = {"VRP_HIGH": vrp[d] >= st.median(pv), "QUIET_OPEN": orng[d] <= st.median(po)}

# ── rules: (day selector, structure, filter) ──────────────────────────────────
nx = lambda d: not is_exp(d)
RULES = {
    "IF0_VRP": (is_exp, 200, lambda f: f["VRP_HIGH"]),
    "IF0_QUIET": (is_exp, 200, lambda f: f["QUIET_OPEN"]),
    "IF0_W300_VRP": (is_exp, 300, lambda f: f["VRP_HIGH"]),
    "NX_FLY_BOTH": (nx, 200, lambda f: f["VRP_HIGH"] and f["QUIET_OPEN"]),
}


def ci(rs, n=4000):
    rnd = random.Random(7)
    ms = sorted(st.mean(rnd.choices(rs, k=len(rs))) for _ in range(n))
    return ms[int(.025 * n)], ms[int(.975 * n)]


def mean(xs):
    return st.mean(xs) if xs else float("nan")


results = {}
for label, hair, slip in (("REAL", 0.0, 0.25), ("HARSH", 0.03, 0.50)):
    g["HAIRCUT"], g["SLIP"] = hair, slip
    cache = {}
    for name, (sel, wing, filt) in RULES.items():
        kept = {"fresh": [], "seen": []}
        skip = {"fresh": [], "seen": []}
        by_q, inr = defaultdict(list), []
        for d, f in flags.items():
            if not sel(d):
                continue
            if (d, wing) not in cache:
                cache[(d, wing)] = trade(d, fly(wing), T(9, 30), T(15, 0))
            res = cache[(d, wing)]
            if res is None:
                continue
            r, pnl = res
            per = "fresh" if d <= FRESH_END else "seen"
            if filt(f):
                kept[per].append(r)
                if per == "fresh":
                    by_q[f"{d.year}Q{(d.month - 1) // 3 + 1}"].append(r); inr.append(pnl)
            else:
                skip[per].append(r)
        results[(label, name)] = (kept, skip, by_q, inr)

print(f"fresh <= {FRESH_END}; days with features: {len(flags)}")
for name in RULES:
    kept, skip, by_q, inr = results[("REAL", name)]
    hk = results[("HARSH", name)][0]
    fr = kept["fresh"]
    lo, hi = ci(fr) if len(fr) >= 3 else (float("nan"),) * 2
    qpos = sum(st.mean(v) > 0 for v in by_q.values())
    sep_f = mean(fr) - mean(skip["fresh"])
    sep_s = mean(kept["seen"]) - mean(skip["seen"])
    gates = {
        "n>=40": len(fr) >= 40, "mean>0": mean(fr) > 0, "CIlo>-0.05": lo > -0.05,
        "q+>=5": qpos >= 5, "seen>0": mean(kept["seen"]) > 0,
        "sep fresh>0": sep_f > 0, "sep seen>0": sep_s > 0, "harsh>-0.05": mean(hk["fresh"]) > -0.05,
    }
    print(f"\n{name}")
    print(f"  kept   fresh n={len(fr):3} avgR={mean(fr):+.3f} CI[{lo:+.2f},{hi:+.2f}] win={sum(r > 0 for r in fr) / max(1, len(fr)):.0%} "
          f"q+ {qpos}/{len(by_q)} Rs{mean(inr):+,.0f}/lot | seen n={len(kept['seen']):3} avgR={mean(kept['seen']):+.3f}")
    print(f"  skipped fresh n={len(skip['fresh']):3} avgR={mean(skip['fresh']):+.3f} | seen n={len(skip['seen']):3} avgR={mean(skip['seen']):+.3f}")
    print(f"  all    fresh avgR={mean(fr + skip['fresh']):+.3f} | seen avgR={mean(kept['seen'] + skip['seen']):+.3f}")
    print(f"  harsh kept fresh avgR={mean(hk['fresh']):+.3f}")
    print("  gates: " + ", ".join(f"{k} {'ok' if v else 'FAIL'}" for k, v in gates.items())
          + f" -> {'PASS' if all(gates.values()) else 'fail'}")
