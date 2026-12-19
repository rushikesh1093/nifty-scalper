"""Runs PROTOCOL7_2026-10-30.md: expiry-day iron fly variants and directional credit
spreads on the protocol-5 signals, priced with protocol3_screen.py's calibrated model.
usage (from try12/backend, for protocol 5's indicators):
    python -B ../../research/protocol7_screen.py ../../research/nifty_history.db ../../research/live_options.db"""
import random
import statistics as st
from collections import defaultdict
from datetime import datetime, time as T, timedelta

here = __file__.replace("protocol7_screen.py", "")

# protocol 3: data, expiries, calibrated leg prices, charges
g3 = {"__name__": "lib", "__file__": here + "protocol3_screen.py"}
exec(open(here + "protocol3_screen.py", encoding="utf-8").read().split("RULES = {")[0], g3)
order, at, spot, vix = g3["order"], g3["at"], g3["spot"], g3["vix"]
expiry_for, price, costs, LOT, FRESH_END = g3["expiry_for"], g3["price"], g3["costs"], g3["LOT"], g3["FRESH_END"]
idx = {d: k for k, d in enumerate(order)}

# protocol 5: its signals, with the spot walker swapped for a recorder of (entry minute, side)
g5 = {"__name__": "lib", "__file__": here + "protocol5_screen.py"}
exec(open(here + "protocol5_screen.py", encoding="utf-8").read().split("RULES = [")[0], g5)
_sig = []


def _record(i0, side, *a, **kw):
    _sig.append((g5["bars"][i0][0] + timedelta(minutes=1), side))
    return 0.0


g5["walk"] = _record


def signals(fn):
    _sig.clear()
    fn()
    return {t.date(): (t.time(), s) for t, s in _sig}            # one a day for both rules


def trade(day, legs_at, entry, exit_t, exp=None, stop_credit_x=None):
    """legs_at(atm) -> [(strike, call, our side)]. R = P&L / max loss, net of charges."""
    exp = exp or expiry_for(day)
    S0, v0 = at(spot, day, entry), at(vix, day, entry)
    if S0 is None or v0 is None or entry >= exit_t:
        return None
    legs = legs_at(round(S0 / 50) * 50)
    open_px = [price(day, entry, exp, K, c, S0, v0, s) for K, c, s in legs]
    credit = sum(-s * p for (K, c, s), p in zip(legs, open_px))
    width = max(abs(a[0] - b[0]) for a in legs for b in legs if a[1] == b[1] and a[2] != b[2])
    max_loss = width * LOT - credit * LOT
    if credit <= 0 or max_loss <= 0:
        return None

    def mtm(t):
        S, v = at(spot, day, t), at(vix, day, t)
        close_px = [price(day, t, exp, K, c, S, v, -s) for K, c, s in legs]
        return sum(s * (cp - op) for (K, c, s), op, cp in zip(legs, open_px, close_px)) * LOT, close_px

    t_exit = exit_t
    if stop_credit_x is not None:
        t = datetime.combine(day, entry)
        while t.time() < exit_t:
            t += timedelta(minutes=5)
            if t.time() < exit_t and mtm(t.time())[0] <= -stop_credit_x * credit * LOT:
                t_exit = t.time()
                break
    pnl, close_px = mtm(t_exit)
    sold = sum(op for (K, c, s), op in zip(legs, open_px) if s < 0) + \
        sum(cp for (K, c, s), cp in zip(legs, close_px) if s > 0)
    bought = sum(op for (K, c, s), op in zip(legs, open_px) if s > 0) + \
        sum(cp for (K, c, s), cp in zip(legs, close_px) if s < 0)
    pnl -= costs(sold, bought, orders=2 * len(legs))
    return pnl / max_loss, pnl


def fly(wing):
    return lambda a: [(a, True, -1), (a, False, -1), (a + wing, True, +1), (a - wing, False, +1)]


def is_exp(d):
    return expiry_for(d) == d


def before_exp(d):
    k = idx[d]
    return k + 1 < len(order) and expiry_for(d) == order[k + 1]


def credit_spread(sig_fn):
    sigs = signals(sig_fn)

    def rule(d):
        if d not in sigs:
            return None
        t, side = sigs[d]
        legs = (lambda a: [(a, False, -1), (a - 200, False, +1)]) if side > 0 else \
               (lambda a: [(a, True, -1), (a + 200, True, +1)])
        return trade(d, legs, t, T(14, 45))
    return rule


RULES = {
    "IF0": lambda d: trade(d, fly(200), T(9, 30), T(15, 0)) if is_exp(d) else None,
    "IF0_1030": lambda d: trade(d, fly(200), T(10, 30), T(15, 0)) if is_exp(d) else None,
    "IF0_1200": lambda d: trade(d, fly(200), T(12, 0), T(15, 0)) if is_exp(d) else None,
    "IF0_W150": lambda d: trade(d, fly(150), T(9, 30), T(15, 0)) if is_exp(d) else None,
    "IF0_W300": lambda d: trade(d, fly(300), T(9, 30), T(15, 0)) if is_exp(d) else None,
    "IF0_STOP": lambda d: trade(d, fly(200), T(9, 30), T(15, 0), stop_credit_x=1.5) if is_exp(d) else None,
    "IF1": lambda d: trade(d, fly(200), T(9, 30), T(15, 0)) if before_exp(d) else None,
    "CS_ER3M": None, "CS_FCBRT": None,
}


def ci(rs, n=4000):
    rnd = random.Random(7)
    ms = sorted(st.mean(rnd.choices(rs, k=len(rs))) for _ in range(n))
    return ms[int(.025 * n)], ms[int(.975 * n)]


for label, hair, slip in (("REAL costs (Rs 0.25/leg, no haircut)", 0.0, 0.25), ("HARSH costs (test 3)", 0.03, 0.50)):
    g3["HAIRCUT"], g3["SLIP"] = hair, slip
    RULES["CS_ER3M"], RULES["CS_FCBRT"] = credit_spread(g5["er_3m"]), credit_spread(g5["fcb_retest"])
    print(f"\n== {label} ==  fresh <= {FRESH_END}")
    for name, fn in RULES.items():
        fresh, seen, by_q, rs_inr = [], [], defaultdict(list), []
        for d in order:
            res = fn(d)
            if res is None:
                continue
            r, pnl = res
            if d <= FRESH_END:
                fresh.append(r); rs_inr.append(pnl); by_q[f"{d.year}Q{(d.month - 1) // 3 + 1}"].append(r)
            else:
                seen.append(r)
        if len(fresh) < 3:
            print(f"{name:9} fresh n={len(fresh)}"); continue
        lo, hi = ci(fresh)
        qpos = sum(st.mean(v) > 0 for v in by_q.values())
        ok = len(fresh) >= 40 and st.mean(fresh) > 0 and lo > -0.05 and qpos >= 5
        print(f"{name:9} seen n={len(seen):3} avgR={st.mean(seen) if seen else float('nan'):+.3f} | FRESH n={len(fresh):3} "
              f"win={sum(r > 0 for r in fresh) / len(fresh):4.0%} avgR={st.mean(fresh):+.3f} CI[{lo:+.2f},{hi:+.2f}] "
              f"q+ {qpos}/{len(by_q)} Rs{st.mean(rs_inr):+,.0f}/lot worst={min(fresh):+.2f} -> {'PASS' if ok else 'fail'}")
