"""Collect causal entry opportunities before portfolio and option gates. Source databases are read only."""
import asyncio
from collections import defaultdict, Counter
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import sqlite3
from unittest.mock import patch

from app.core.paper_budget import budget_params
from app.research import eight_strategy, sim, data
from app.runtime.context import using
from app.strategies import strategies
from app.services.trading.exit_plan import ExitPlan
from app.services.replay.ports_impl import ReplayClock

ROOT = Path(__file__).resolve().parents[4] / "research"
OUT = ROOT / "capital"
ONE = timedelta(minutes=1)


async def local_records():
    from app.db.base import AsyncSessionLocal, engine
    from sqlalchemy import text
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(text("SET TRANSACTION READ ONLY"))
            vix = list(await db.execute(text("""
                SELECT timestamp, close FROM ohlc WHERE token='26017' AND interval='ONE_MINUTE'""")))
            snaps = list(await db.execute(text("""
                SELECT snapshot_time,token,expiry,strike,option_type,ltp,bid,ask,oi,volume
                FROM option_chain_snapshots WHERE underlying='NIFTY' ORDER BY snapshot_time""")))
            return vix, snaps
    finally:
        await engine.dispose()


def candidates(sessions, *, profile=None):
    # Rejected entries must not suppress later signals. Generate on completed bars
    # while flat, then replay only the matching windows through the actual runner.
    clock = ReplayClock(datetime(2000, 1, 1, tzinfo=timezone.utc))
    index = eight_strategy.BarIndex([bar for s in sessions for bar in s.candles])
    tail = []
    result = []
    with using(sim.research_context(clock, profile or budget_params(30000))), patch.object(strategies, "resample", index):
        rules = [strategies.EMARSIPullback15mStrategy(), strategies.MomentumBurstStrategy()]
        for s in sessions:
            for i in range(20, len(s.candles)):
                at = s.candles[i]["timestamp"]
                if at.minute % 5 or at.hour > 13 or sim._blocked(at.time()):
                    continue
                if s.candles[i-1]["timestamp"] + ONE != at:
                    continue
                today = s.candles[:i]
                clock.set(at+timedelta(seconds=2))
                for rule in rules:
                    if not sim._evaluates_at(rule, at):
                        continue
                    rule.history = (tail+today)[-500:]
                    sig = sim.run_sync(rule.evaluate(today, {}))
                    if not sig:
                        continue
                    plan = ExitPlan.from_dict(sig.exit_plan).at_fill(s.candles[i]["open"])
                    if plan:
                        result.append(dict(at=at.isoformat(), name=rule.name, idx=i,
                                           plan=plan.to_dict(), spot=sig.spot_price))
            tail = (tail+s.candles)[-500:]
    return result


def collect():
    logging.disable(logging.WARNING)
    OUT.mkdir(exist_ok=True)
    dataset = eight_strategy.history(ROOT/"nifty_history.db", True)
    events = candidates(dataset.sessions)
    wanted = {(datetime.fromisoformat(e["at"])-ONE).strftime("%Y-%m-%dT%H:%M") for e in events}
    vix_rows, snapshots = asyncio.run(local_records())
    vix = {ts.astimezone(data.IST).strftime("%Y-%m-%dT%H:%M"): px for ts, px in vix_rows}
    with sqlite3.connect((ROOT/"nifty_history.db").as_uri()+"?mode=ro", uri=True) as db:
        vix.update({ts[:16]: px for ts, px in db.execute("SELECT ts,close FROM candles WHERE token='99926017'")})
    chains = defaultdict(dict)
    from app.research.quality import reason
    for ts, token, exp, strike, kind, ltp, bid, ask, oi, volume in snapshots:
        key = ts.astimezone(data.IST).strftime("%Y-%m-%dT%H:%M")
        if key in wanted and not reason(key, str(exp), ltp, bid, ask):
            chains[key][str(token)] = [str(exp), strike, kind, ltp, bid, ask, oi, volume,
                                       round(62-ts.second-ts.microsecond/1e6, 2)]
    for path in (ROOT/"options_archive.db", Path("backups/options_archive.db")):
        with sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True) as db:
            for minute, token, *fields in db.execute("""
                    SELECT minute,token,expiry,strike,opt,ltp,bid,ask,oi,volume_cum
                    FROM opt_min WHERE underlying='NIFTY'"""):
                if reason(minute, fields[0], *fields[3:6]):
                    continue
                if minute in wanted:
                    chains[minute][str(token)] = fields + [2]
    windows = []
    for e in events:
        at = datetime.fromisoformat(e["at"])
        e["vix"] = vix.get((at-ONE).strftime("%Y-%m-%dT%H:%M"))
    tail = []
    for s in dataset.sessions:
        bars = [dict(bar,timestamp=bar["timestamp"].isoformat()) for bar in s.candles]
        for idx in range(20,len(bars)):
            minute = bars[idx-1]["timestamp"][:16]
            if (minute in chains and minute in wanted and
                    datetime.fromisoformat(bars[idx]["timestamp"]) - ONE ==
                    datetime.fromisoformat(bars[idx-1]["timestamp"])):
                windows.append(dict(at=bars[idx]["timestamp"], spot=bars[idx]["open"],
                                    bars=(tail+bars[:idx])[-500:], vix=vix.get(minute),
                                    quotes=chains[minute]))
        tail = (tail+bars)[-500:]
    (OUT/"coverage.json").write_text(json.dumps(dataset.quality,indent=2))
    (OUT/"signals.json").write_text(json.dumps(events))
    (OUT/"windows.json").write_text(json.dumps(windows))
    print(len(events),Counter(r["name"] for r in events),len(windows),flush=True)
    print([(w["at"][:16],len(w["quotes"]),w["vix"]) for w in windows],flush=True)


if __name__ == "__main__":
    collect()
