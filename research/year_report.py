"""Per-strategy, per-quarter and per-month report of a replay run.
usage: python year_report.py RUN_DB [label]"""
import math
import random
import sqlite3
import statistics as st
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
db = sqlite3.connect(sys.argv[1]); db.row_factory = sqlite3.Row
rid = db.execute("select run_id from replay_runs order by created_at desc limit 1").fetchone()[0]
pos = db.execute("select * from paper_positions where run_id=? and is_open=0 order by exit_time",
                 (rid,)).fetchall()


def ist(s):
    return datetime.fromisoformat(s.replace(" ", "T")[:19]).replace(tzinfo=timezone.utc).astimezone(IST)


def q(d):
    return f"{d.year}Q{(d.month - 1) // 3 + 1}"


def ci(rs, n=3000):
    if len(rs) < 3:
        return float("nan"), float("nan")
    rnd = random.Random(11)
    ms = sorted(st.mean(rnd.choices(rs, k=len(rs))) for _ in range(n))
    return ms[int(.025 * n)], ms[int(.975 * n)]


def line(rows):
    if not rows:
        return "      -"
    R = [r["r_multiple"] or 0.0 for r in rows]
    net = sum(r["net_pnl"] for r in rows)
    return f"{len(rows):4} {st.mean(R):+6.2f} {net:>9,.0f}"


strats = sorted({r["strategy_name"] for r in pos})
quarters = sorted({q(ist(r["entry_time"])) for r in pos})
print(f"run {rid}: {len(pos)} closed trades, "
      f"{len({ist(r['entry_time']).date() for r in pos})} trading days with a trade\n")
print("per strategy x quarter (trades  avgR  net Rs)")
print(f"{'':24}" + "".join(f"{x:>21}" for x in quarters + ['YEAR']))
for s in strats + ["ALL"]:
    rows = [r for r in pos if s == "ALL" or r["strategy_name"] == s]
    cells = [line([r for r in rows if q(ist(r["entry_time"])) == x]) for x in quarters] + [line(rows)]
    print(f"{s:24}" + "".join(f"{c:>21}" for c in cells))

print("\nper strategy, year: win%, avg R, t, 95% CI, net, costs")
for s in strats + ["ALL"]:
    rows = [r for r in pos if s == "ALL" or r["strategy_name"] == s]
    R = [r["r_multiple"] or 0.0 for r in rows]
    sd = st.stdev(R) if len(R) > 1 else 0
    t = st.mean(R) / (sd / math.sqrt(len(R))) if sd else 0
    lo, hi = ci(R)
    costs = sum((r["brokerage"] or 0) + (r["statutory_charges"] or 0) for r in rows)
    print(f"  {s:24} n={len(R):4} win={sum(r['net_pnl'] > 0 for r in rows) / len(rows):4.0%} "
          f"avgR={st.mean(R):+.3f} t={t:+.2f} CI[{lo:+.2f},{hi:+.2f}] net=Rs{sum(r['net_pnl'] for r in rows):>9,.0f} "
          f"costs=Rs{costs:,.0f}")

print("\nmonth   trades      net Rs   cumulative")
cum, by_m = 0.0, defaultdict(list)
for r in pos:
    by_m[ist(r["exit_time"]).strftime("%Y-%m")].append(r["net_pnl"])
for m in sorted(by_m):
    cum += sum(by_m[m])
    print(f"{m}  {len(by_m[m]):6} {sum(by_m[m]):>11,.0f} {cum:>12,.0f}")

eq = peak = dd = 0.0
days = defaultdict(float)
for r in pos:
    eq += r["net_pnl"]; peak = max(peak, eq); dd = min(dd, eq - peak)
    days[ist(r["exit_time"]).date()] += r["net_pnl"]
print(f"\nmax drawdown Rs{dd:,.0f} | worst day Rs{min(days.values()):,.0f} | best day Rs{max(days.values()):,.0f}")
reg = db.execute("select regime, count(*) from regime_states where run_id=? group by 1 order by 2 desc",
                 (rid,)).fetchall()
tot = sum(n for _, n in reg)
print("regime time:", ", ".join(f"{k} {n / tot:.0%}" for k, n in reg[:8]))
