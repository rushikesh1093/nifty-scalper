"""
Research backfill (24 Oct 2026): AngelOne historical 1-minute candles into a
separate SQLite database. Never writes to the trading database (it reads only
the instrument master, for the live NIFTY futures tokens).

    cd C:/Users/rushi/Downloads/try12fin/try12/backend
    python -B ../../research/backfill_history.py [--from 2025-10-23] [--to 2026-10-23]

Resumable: a 30-day chunk already stored for a token is skipped. Requests go
through the app's shared Redis background budget. Research admission can
recheck spacing twice within one extra second. A deferral stops the run
without recording the pending chunk. Resume later with the same arguments.

Stored: NIFTY 50 spot (99926000), India VIX (99926017), and every live NIFTY
future (expired contracts are not in AngelOne's instrument master, so futures
cover only the live contracts' lifetimes).
"""
from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, ".")                                 # run from try12/backend

DB = Path(__file__).resolve().parent / "nifty_history.db"
CHUNK_DAYS = 30
SCHEMA = """
create table if not exists candles (
    token text not null, kind text not null, symbol text not null,
    ts text not null,                     -- IST, 'YYYY-MM-DDTHH:MM:SS+05:30' as AngelOne returns it
    open real, high real, low real, close real, volume real,
    primary key (token, ts));
create table if not exists chunks (
    token text not null, start text not null, "end" text not null, rows integer not null,
    fetched_at text not null, primary key (token, start));
"""


async def futures_tokens():
    from sqlalchemy import text
    from app.db.base import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(text(
            "select token, symbol from instruments where name='NIFTY' and "
            "instrument_type='FUTIDX' and expiry >= current_date order by expiry"))).all()
    return [(r.token, "NFO", "FUT", r.symbol) for r in rows]


async def main(frm: date, to: date) -> None:
    from contextlib import closing
    from redis.asyncio import from_url
    from app.core.config import settings
    from app.services.broker.angel_client import AngelClient

    # Attach only the quota store. Never replace the backend's Redis session
    # tokens with a research login or use a separate local quota.
    async with from_url(settings.REDIS_URL, decode_responses=True) as redis:
        client = AngelClient(history_redis=redis)
        try:
            with closing(sqlite3.connect(DB)) as con:
                await backfill(con, frm, to, client)
        finally:
            await client.close()


async def backfill(con, frm: date, to: date, angel_client) -> None:
    from datetime import datetime
    from app.services.broker.angel_client import HistoryDeferred

    con.executescript(SCHEMA)
    series = [("99926000", "NSE", "SPOT", "NIFTY"), ("99926017", "NSE", "VIX", "INDIAVIX")]
    series += await futures_tokens()
    for token, exch, kind, symbol in series:
        d, got = frm, 0
        while d <= to:
            e = min(d + timedelta(days=CHUNK_DAYS - 1), to)
            if con.execute("select 1 from chunks where token=? and start=?", (token, str(d))).fetchone():
                d = e + timedelta(days=1)
                continue
            try:
                rows = await angel_client.get_candle_data(exch, token, "ONE_MINUTE",
                                                          f"{d} 09:15", f"{e} 15:30",
                                                          research=True)
            except HistoryDeferred:
                raise
            except Exception as exc:                   # leave the chunk unrecorded: retried next run
                print(f"  {symbol} {d}..{e}: ERROR {type(exc).__name__}: {exc}")
                d = e + timedelta(days=1)
                continue
            con.executemany("insert or replace into candles values (?,?,?,?,?,?,?,?,?)",
                            [(token, kind, symbol, r[0], *r[1:6]) for r in rows])
            con.execute("insert or replace into chunks values (?,?,?,?,?)",
                        (token, str(d), str(e), len(rows), datetime.now().isoformat(timespec="seconds")))
            con.commit()
            got += len(rows)
            print(f"  {symbol:16} {d}..{e}: {len(rows):6} candles")
            d = e + timedelta(days=1)
        n, a, b = con.execute("select count(*), min(ts), max(ts) from candles where token=?",
                              (token,)).fetchone()
        print(f"{symbol}: +{got} this run, {n} stored, {a} .. {b}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="frm", type=date.fromisoformat, default=date(2025, 10, 23))
    ap.add_argument("--to", type=date.fromisoformat, default=date(2026, 10, 23))
    a = ap.parse_args()
    asyncio.run(main(a.frm, a.to))
