"""Run the registered NIFTY strategies on the candle store and optional local history.

From backend: python -m app.research.eight_strategy --local --out ../../research/eight/fixed
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
from bisect import bisect_left, bisect_right
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from app.core.trading_params import TradingParams
from app.research import data, sim
from app.strategies import strategies
from app.strategies.indicators import resample


async def local_history():
    from sqlalchemy import text
    from app.db.base import AsyncSessionLocal, engine

    try:
        async with AsyncSessionLocal() as db:
            await db.execute(text("SET TRANSACTION READ ONLY"))
            rows = await db.execute(text("""
                SELECT token, symbol, timestamp, open, high, low, close, volume
                FROM ohlc WHERE interval='ONE_MINUTE'
                  AND (token IN ('26000', '26017') OR symbol LIKE 'NIFTY%FUT')
                ORDER BY timestamp
            """))
            return list(rows)
    finally:
        await engine.dispose()


def history(path, local):
    dataset = data.load(str(path))
    extra = asyncio.run(local_history()) if local else []
    sessions = {session.day: session for session in dataset.sessions}
    spot = defaultdict(dict)
    futures = defaultdict(dict)
    vix = {}
    for token, symbol, stamp, opening, high, low, close, volume in extra:
        candle = data._candle(stamp.isoformat(), opening, high, low, close, volume)
        if not candle or not 0 < candle["low"] <= min(opening, close) <= max(opening, close) <= high:
            continue
        minute = candle["timestamp"]
        day = minute.date()
        if day.weekday() >= 5:
            continue
        if token == "26000":
            spot[day][minute] = candle
        elif token == "26017":
            vix.setdefault(day, float(opening))
        else:
            futures[day].setdefault(minute, candle)

    for day, minutes in spot.items():
        if day in sessions:
            minutes.update({bar["timestamp"]: bar for bar in sessions[day].candles})
        if len(minutes) < data.MIN_SESSION_MINUTES:
            dataset.quality["sessions_excluded_short"][str(day)] = len(minutes)
            continue
        bars = [minutes[key] for key in sorted(minutes)]
        if day in sessions:
            sessions[day].candles = bars
        else:
            sessions[day] = data.Session(day, bars, list(futures[day].values()), vix.get(day))
            dataset.quality["sessions_excluded_short"].pop(str(day), None)

    days = sorted(day for day in sessions if day.weekday() < 5)
    dataset.quality["weekends_excluded"] = sorted(str(day) for day in sessions if day.weekday() >= 5)
    dataset.sessions = [sessions[day] for day in days]
    for session in dataset.sessions:
        session.missing_minutes = data.FULL_SESSION_MINUTES - len(session.candles)
    dataset.quality.update(
        start=str(days[0]), end=str(days[-1]), sessions=len(days),
        sessions_with_missing_minutes=sum(bool(session.missing_minutes) for session in dataset.sessions),
        missing_minutes_total=sum(session.missing_minutes for session in dataset.sessions),
        sessions_without_futures_volume=[str(session.day) for session in dataset.sessions if not session.fut_candles],
        sessions_without_vix=[str(session.day) for session in dataset.sessions if session.vix_open is None],
        expiry_sessions=len(data.expiry_days(days)),
    )
    return dataset


class BarIndex:
    """Cache complete bars, exposing only bars fully inside the requested history."""
    def __init__(self, candles):
        self.candles = candles
        self.index = {}

    def __call__(self, candles, minutes):
        if not candles:
            return []
        if minutes not in self.index:
            bars = resample(self.candles, minutes)
            self.index[minutes] = [bar["start"] for bar in bars], [bar["end"] for bar in bars], bars
        starts, ends, bars = self.index[minutes]
        left = bisect_left(starts, candles[0]["timestamp"])
        right = bisect_right(ends, candles[-1]["timestamp"] + timedelta(minutes=1))
        return bars[left:right]


def features(session, k, history, today, trade):
    return {
        "move15": trade.sign * (trade.plan_entry - today[-15:][0]["open"]),
        "body": trade.sign * (trade.plan_entry - today[-1]["open"]),
        "opening": trade.sign * (trade.plan_entry - today[0]["open"]),
    }


class Pullback2R(strategies.VWAPEMAPullbackStrategy):
    @staticmethod
    def research_fill_plan(plan):
        plan.spot_t1 = None
        plan.target_r = 2
        plan.min_spot_risk = 20
        plan.breakeven_trigger = round(2 * plan.spot_entry - plan.spot_stop, 2)
        return plan.at_fill(plan.spot_entry)

    def candle_exit(self, plan, candles, indicators):
        return None  # Replaced by fixed target, stop and breakeven.


def run_chunk(job):
    chunk, prior, tail, experiments = job
    logging.disable(logging.WARNING)
    output = []
    all_spot = tail + [bar for session in chunk for bar in session.candles]
    all_futures = [bar for session in chunk for bar in session.fut_candles]
    spot = BarIndex(all_spot)
    future = BarIndex(all_futures)
    future_ids = {id(bar) for bar in all_futures}

    def indexed(candles, minutes):
        index = future if candles and id(candles[0]) in future_ids else spot
        return index(candles, minutes)

    with patch.object(strategies, "resample", indexed):
        factories = {type(s): "BASE" for s in strategies.build_original_strategies()}
        if experiments:
            factories = {strategies.MomentumBurstStrategy: "Momentum2R",
                         strategies.EMARSIPullback15mStrategy: "MorningPullback",
                         Pullback2R: "Pullback2R"}
        params = TradingParams(momentum_2r=experiments, ema_rsi_morning_only=experiments)
        for factory, variant in factories.items():
            trades = sim.run_days(factory, chunk, tail, prior, variant, feature_fn=features, params=params)
            output.extend(trade.row() for trade in trades)
    return output


def run(dataset, out, workers, experiments=False):
    jobs = []
    sessions = dataset.sessions
    for offset in range(0, len(sessions), 15):
        tail = [bar for day in sessions[max(0, offset - 2):offset] for bar in day.candles]
        prior = sessions[offset - 1] if offset else None
        jobs.append((sessions[offset:offset + 15], prior, tail[-sim.HISTORY_CANDLES:], experiments))
    with ProcessPoolExecutor(max_workers=workers) as pool:
        with (out / "trades.csv").open("w", encoding="utf8", newline="") as stream:
            writer = None
            for number, rows in enumerate(pool.map(run_chunk, jobs), 1):
                if rows and not writer:
                    writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
                    writer.writeheader()
                if rows:
                    writer.writerows(rows)
                    stream.flush()
                print(number, "/", len(jobs), "trades", len(rows), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=Path("../../research/nifty_history.db"))
    parser.add_argument("--local", action="store_true")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--experiments", action="store_true")
    args = parser.parse_args()
    args.out.mkdir(exist_ok=True, parents=True)
    dataset = history(args.db, args.local)
    print(dataset.quality, flush=True)
    (args.out / "coverage.json").write_text(json.dumps(dataset.quality, indent=2))
    run(dataset, args.out, args.workers, args.experiments)


if __name__ == "__main__":
    main()
