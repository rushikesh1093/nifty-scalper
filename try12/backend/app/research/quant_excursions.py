"""Read-only historical execution diagnostics for the small-account study."""

import asyncio
import csv
import json
import sqlite3
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from statistics import mean, median
from types import SimpleNamespace

from app.research import data, sim
from app.research import walkforward as wf
from app.research.budget_history import ONE, ROOT
from app.research.eight_review import save
from app.services.trading.regime_v2 import classify_v2

OUT = ROOT / "quant"
SPLIT = "2025-10-23"
LAST = "2026-12-11"
ARCHIVES = (
    ROOT / "options_archive.db",
    Path(__file__).resolve().parents[2] / "backups/options_archive.db",
)


def period(day):
    return "train" if str(day) < SPLIT else "retest" if str(day) <= LAST else "forward"


def held(bars, t):
    """Stop the adverse-first intrabar path at the execution, including gaps."""
    moves = [0.0, t.sign * (t.exit_px - t.entry)]
    for i in range(t.entry_idx, t.exit_idx + 1):
        path = sim._path(bars[i], t.side)
        if i == t.exit_idx:
            if t.exit_reason in ("SPOT_SL", "TARGET"):
                if abs(path[0] - t.exit_px) < 0.0001:
                    break
                path = path[: 1 if t.exit_reason == "SPOT_SL" else 2]
            elif t.exit_reason in ("TIME_EXIT", "EOD", "SESSION_EXIT"):
                break
        moves.extend(t.sign * (px - t.entry) for px in path)
    return round(max(moves), 3), round(min(moves), 3)


def audit(sessions):
    rows = []
    groups = defaultdict(list)
    for src in (
        "eight/fixed/trades",
        "eight/experiments/trades",
        "replacements/paper-trades",
    ):
        with (ROOT / (src + ".csv")).open(encoding="utf8") as file:
            for r in csv.DictReader(file):
                s, tail = sessions[datetime.fromisoformat(r["day"]).date()]
                for k in (
                    "entry",
                    "stop0",
                    "exit_px",
                    "risk_pts",
                    "r_gross",
                    "hold_min",
                ):
                    r[k] = float(r[k])
                for k in ("entry_idx", "exit_idx"):
                    r[k] = int(r[k])
                t = SimpleNamespace(**r, sign=1 if r["side"] == "BUY" else -1)
                assert (
                    s.candles[t.entry_idx]["timestamp"].strftime("%H:%M")
                    == t.entry_time
                )
                up, down = held(s.candles, t)
                report = dict(
                    source=src,
                    period=period(t.day),
                    strategy=t.strategy,
                    variant=t.variant,
                    day=t.day,
                    side=t.side,
                    entry_time=t.entry_time,
                    exit_time=t.exit_time,
                    exit_reason=t.exit_reason,
                    entry=t.entry,
                    exit=t.exit_px,
                    stop=t.stop0,
                    risk=t.risk_pts,
                    mfe_pts=up,
                    mae_pts=down,
                    mfe_r=round(up / t.risk_pts, 4),
                    mae_r=round(down / t.risk_pts, 4),
                    gross_r=t.r_gross,
                    proxy_net_r=wf.apply_costs(r, wf.COST_MODELS["MEASURED"])["r_net"],
                    **sim.excursions(s, t),
                )
                rows.append(report)
                dims = {"all": "all"}
                if t.variant in ("Momentum2R", "MorningPullback"):
                    today = s.candles[: t.entry_idx]
                    regime = classify_v2(today, (tail + today)[-500:])
                    report.update(
                        vol=regime.vol,
                        opening=regime.or_side,
                        direction=t.side,
                        hour=t.entry_time[:2],
                        risk_band="<=14" if t.risk_pts <= 14 else ">14",
                    )
                    dims.update(
                        {
                            k: report[k]
                            for k in (
                                "vol",
                                "opening",
                                "direction",
                                "hour",
                                "risk_band",
                            )
                        }
                    )
                for feature, value in dims.items():
                    groups[
                        t.strategy, t.variant, feature, value, report["period"]
                    ].append(report)
    save(OUT / "excursions.csv", rows)
    results = []
    for (name, variant, feature, value, phase), trades in sorted(groups.items()):
        results.append(
            {
                "strategy": name,
                "variant": variant,
                "feature": feature,
                "value": value,
                "period": phase,
                "n": len(trades),
                "median_risk": median(t["risk"] for t in trades),
                "median_mfe": median(t["mfe_r"] for t in trades),
                "median_mae": median(t["mae_r"] for t in trades),
                "hit_2r_first_pct": round(
                    100 * mean(t["first"] == "2R" for t in trades), 2
                ),
                "avg_proxy_r": round(mean(t["proxy_net_r"] for t in trades), 4),
            }
        )
    save(OUT / "conditions.csv", results)
    print("Historical rows", len(rows), flush=True)


async def paper_positions():
    from sqlalchemy import text

    from app.db.base import AsyncSessionLocal, engine

    try:
        async with AsyncSessionLocal() as db:
            await db.execute(text("SET TRANSACTION READ ONLY"))
            return list(
                await db.execute(
                    text("""
                SELECT id,strategy_name,symbol,entry_time,exit_time,actual_entry,actual_exit,quantity,net_pnl
                FROM paper_positions WHERE run_id='PAPER' AND NOT is_open ORDER BY entry_time""")
                )
            )
    finally:
        await engine.dispose()


def paper_audit():
    from app.research.quality import reason
    rows = []
    for pid, name, symbol, start, end, buy, sell, qty, net in asyncio.run(
        paper_positions()
    ):
        start, end = start.astimezone(data.IST), end.astimezone(data.IST)
        lo = start.replace(second=0, microsecond=0) + ONE
        hi = end.replace(second=0, microsecond=0)
        marks = {}
        for path in ARCHIVES:
            with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
                for minute, bid, expiry, ltp, ask in db.execute(
                    "SELECT minute,bid,expiry,ltp,ask FROM opt_min WHERE symbol=? AND minute>=? AND minute<? AND bid>0",
                    (symbol, lo.isoformat()[:16], hi.isoformat()[:16]),
                ):
                    if not reason(minute, expiry, ltp, bid, ask):
                        marks[minute] = float(bid)
        prices = [float(buy), float(sell), *marks.values()]
        rows.append(
            {
                "id": pid,
                "strategy": name,
                "symbol": symbol,
                "start": start,
                "end": end,
                "buy": buy,
                "sell": sell,
                "qty": qty,
                "net": net,
                "bid_minutes": len(marks),
                "full_minutes": max(0, (hi - lo) // ONE),
                "observed_mfe_rupees": round((max(prices) - float(buy)) * qty, 2),
                "observed_mae_rupees": round((min(prices) - float(buy)) * qty, 2),
            }
        )
    save(OUT / "paper-excursions.csv", rows)
    print("Paper positions", len(rows), flush=True)


def modeled_audit(sessions):
    """Mark completed minutes to bid. Avoid assigning the exit bar's extremes after execution."""
    from app.research.budget_model import quote

    events = {
        (e["at"], e["name"]): e
        for e in json.loads((ROOT / "capital/signals.json").read_text())
    }
    rows = []
    with (ROOT / "capital/model-trades.csv").open(encoding="utf8") as file:
        for row in csv.DictReader(file):
            e = events[row["at"], row["strategy"]]
            session, _ = sessions[date.fromisoformat(row["trading_day"])]
            scenario = row["scenario"]
            iv = (
                e["vix"]
                * {"LOWER_IV": 0.85, "HIGHER_IV": 1.15}.get(scenario, 1.0)
                / 100
            )
            width = 0.005 if scenario == "WIDE" else 0.0025
            prices = [float(row["buy"]), float(row["sell"])]
            for bar in session.candles[e["idx"] :]:
                stamp = bar["timestamp"]
                if stamp.strftime("%H:%M") == row["exit_time"]:
                    break
                for px in sim._path(bar, e["plan"]["side"]):
                    _, bid, _ = quote(
                        px,
                        float(row["strike"]),
                        stamp,
                        date.fromisoformat(row["expiry"]),
                        row["kind"] == "CE",
                        iv,
                        width,
                    )
                    prices.append(bid)
            else:
                raise ValueError("Missing archived exit minute")
            rows.append(
                dict(
                    row,
                    observed_mfe_rupees=round(
                        (max(prices) - prices[0]) * int(row["qty"]), 2
                    ),
                    observed_mae_rupees=round(
                        (min(prices) - prices[0]) * int(row["qty"]), 2
                    ),
                )
            )
    save(OUT / "model-excursions.csv", rows)
    print("Prior modeled fills", len(rows), flush=True)


def load():
    from app.research.eight_strategy import history

    OUT.mkdir(exist_ok=True)
    dataset = history(ROOT / "nifty_history.db", True)
    sessions, tail = {}, []
    for s in dataset.sessions:
        sessions[s.day] = s, tail
        tail = (tail + s.candles)[-500:]
    return sessions


if __name__ == "__main__":
    history = load()
    audit(history)
    modeled_audit(history)
    paper_audit()
