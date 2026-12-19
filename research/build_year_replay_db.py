"""
Build a replay database for the whole research year, with the SAME method as the
31-day set (real_stats.py + the futures step, 22-23 Oct 2026):

  * spot: the real NIFTY 1-min path from nifty_history.db, sessions with >= 300 of
    375 minutes, missing minutes forward-filled;
  * options: scripts/make_synthetic_replay_db.populate (Black-Scholes, flat 14% IV,
    ~0.25% half-spread, ample OI/volume), weekly Tuesday expiries;
  * futures: the 48704 series with its volume (AngelOne returns a stitched
    front-month series under that token), plus its FUTIDX instrument row.

    cd <checkout>/try12/backend
    python -B <research>/build_year_replay_db.py <research>/nifty_history.db <out.db>
"""
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, ".")
sys.path.insert(0, "scripts")
import make_synthetic_replay_db as g                          # noqa: E402
from sqlalchemy import create_engine                          # noqa: E402
from app.services.replay.cli import create_sqlite_schema      # noqa: E402

src, out_db = Path(sys.argv[1]), Path(sys.argv[2])
hist = sqlite3.connect(src)


def by_day(token):
    d = defaultdict(dict)
    for ts, o, h, l, c, v in hist.execute(
            "select ts, open, high, low, close, volume from candles where token=?", (token,)):
        t = datetime.fromisoformat(ts)
        k = (t.hour * 60 + t.minute) - 555                     # minutes since 09:15
        if 0 <= k < 375:
            d[t.date()][k] = (o, h, l, c, v)
    return d


spot = by_day("99926000")
days = sorted(d for d in spot if len(spot[d]) >= 300)
print(f"sessions with >= 300 of 375 minutes: {len(days)} ({days[0]} .. {days[-1]})", flush=True)

real_days = []
for d in days:
    m, last, cs = spot[d], None, []
    for k in range(375):
        if k in m:
            last = m[k][:4]
        elif last is None:
            last = next(m[j][:4] for j in sorted(m))
        cs.append(tuple(round(x, 2) for x in last))
    real_days.append(g.SyntheticDay(d, cs))

if out_db.exists():
    out_db.unlink()
create_sqlite_schema(f"sqlite+aiosqlite:///{out_db.as_posix()}")
eng = create_engine(f"sqlite:///{out_db.as_posix()}")
summ = g.populate(eng, real_days,
                  expiries=g.weekly_expiries(days[0], days[-1] + timedelta(days=14), weekday=1))
eng.dispose()
print("options:", {k: summ[k] for k in ("instruments", "ticks", "candles", "snapshots")}, flush=True)

db = sqlite3.connect(out_db)
db.execute("insert into instruments (token,symbol,name,expiry,strike,option_type,instrument_type,"
           "lot_size,tick_size,exchange,is_active,created_at) values ('48704','NIFTY27OCT26FUT',"
           "'NIFTY','2026-10-27',-0.01,NULL,'FUTIDX',65,0.05,'NFO',0,'2026-10-24 00:00:00')")
n = 0
for ts, o, h, l, c, v in hist.execute(
        "select ts, open, high, low, close, volume from candles where token='48704'"):
    t = datetime.fromisoformat(ts).astimezone(timezone.utc).replace(tzinfo=None)
    db.execute("insert into ohlc (token,symbol,exchange,interval,open,high,low,close,volume,oi,"
               "timestamp,created_at) values ('48704','NIFTY27OCT26FUT','NFO','ONE_MINUTE',"
               "?,?,?,?,?,0,?,'2026-10-24 00:00:00')",
               (o, h, l, c, int(v), t.strftime("%Y-%m-%d %H:%M:%S.%f")))
    n += 1
db.commit()
print("futures candles:", n)
print("size:", round(out_db.stat().st_size / 1e9, 2), "GB")
