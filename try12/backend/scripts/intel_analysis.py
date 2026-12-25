"""Read-only analytics. Rupees, IST, observed quotes only."""

import math
import re
from collections import defaultdict
from datetime import datetime, timedelta

from app.services.trading import fills
from app.services.trading.option_selector import choose_expiry
from scripts.observer_metrics import P, excursions, local, metrics

BOOKS = ("Original", "Improved", "Shadow")
DDL = """
CREATE TABLE IF NOT EXISTS quotes(
 at REAL, token TEXT, name TEXT, expiry TEXT, strike REAL, side TEXT, lot INTEGER,
 spot REAL, bid REAL, ask REAL, ltp REAL, oi INTEGER, volume INTEGER,
 bid_qty INTEGER, ask_qty INTEGER, received TEXT, exchange_ts TEXT, age REAL, spread REAL,
 valid INTEGER, PRIMARY KEY(token,at)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS sample ON quotes(at);
CREATE TABLE IF NOT EXISTS checks(day TEXT,slot TEXT,at TEXT,result TEXT, PRIMARY KEY(day,slot));
CREATE TABLE IF NOT EXISTS reports(day TEXT PRIMARY KEY,body TEXT);
CREATE TABLE IF NOT EXISTS integrity_samples(
 day TEXT, at REAL, evidence TEXT, PRIMARY KEY(day,at));
CREATE TABLE IF NOT EXISTS spot_candle_gaps(
 day TEXT, token TEXT, minute TEXT, evidence TEXT, PRIMARY KEY(day,token,minute));
"""


def number(x):
    try:
        n = float(x)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError):
        return None


def sample(now, contract, tick, spot):
    name, token, expiry, strike, side, lot = contract
    bid, ask, ltp = [number(tick.get(k)) for k in ("best_bid", "best_ask", "ltp")]
    age = fills.tick_age_seconds(tick, now)
    if age is not None and local(tick["ts"]) > now:
        age = None
    valid = bool(ltp and ltp > 0 and fills.quote_valid(bid, ask, age, P))
    spread = (
        round(200 * (ask - bid) / (ask + bid), 4)
        if bid and ask and bid + ask > 0
        else None
    )
    return (
        now.timestamp(),
        token,
        name,
        str(expiry),
        strike,
        side,
        lot,
        number(spot),
        bid,
        ask,
        ltp,
        *(
            number(tick.get(k))
            for k in ("oi", "volume", "best_bid_qty", "best_ask_qty")
        ),
        tick.get("ts"),
        tick.get("exchange_ts"),
        age,
        spread,
        int(valid),
    )


def record(db, rows):
    db.executemany(
        "INSERT OR IGNORE INTO quotes VALUES (" + ",".join("?" * 20) + ")", rows
    )
    db.commit()


def point(db, token, at):
    return db.execute(
        "SELECT * FROM quotes WHERE token=? AND at BETWEEN ? AND ? AND valid=1 AND at-age>=? ORDER BY at LIMIT 1",
        (token, at, at + 20, at),
    ).fetchone()


def trade_stats(db, t, sig, now):
    entry = local(t["entry"]).timestamp()
    end = local(t["exit"]).timestamp() if t["exit"] else now.timestamp()
    token = t["token"]
    hi, lo, n = db.execute(
        "SELECT max(bid),min(bid),count(*) FROM quotes WHERE token=? AND at BETWEEN ? AND ? AND valid=1 AND at-age>=?",
        (token, entry, end, entry),
    ).fetchone()
    t.update(
        excursions(t["buy"], t["qty"], hi, lo, t["gross"] if not t["open"] else None)
    )
    t.update(ticks=n, delay=None, drift=None, giveback=None, post={})
    if sig:
        start = local(sig["at"]).timestamp()
        t["delay"] = round(entry - start, 3)
        q = db.execute(
            "SELECT * FROM quotes WHERE token=? AND at BETWEEN ? AND ? AND valid=1 AND at-age>=? ORDER BY at DESC LIMIT 1",
            (token, start - 15, start, start - 15),
        ).fetchone()
        if q:
            t["drift"] = round((t["buy"] - q["ask"]) * t["qty"], 2)
    if t["exit"]:
        if n:
            t["giveback"] = round(max(0, t["mfe"] - t["gross"]), 2)
        for minutes in (5, 10, 15):
            q = point(db, token, end + minutes * 60)
            t["post"][str(minutes)] = (
                round((q["bid"] - t["sell"]) * t["qty"], 2) if q else None
            )
    return t


def missed(db, s, now, p=P):
    """Fixed 15-minute one-lot benchmark. No search for best future strike."""
    at = local(s["at"])
    start = at.timestamp()
    out = {
        "id": s["id"],
        "at": s["at"],
        "strategy": s["strategy"],
        "code": s["code"] or "SKIPPED",
        "reason": s["reason"],
        "net": None,
        "state": "No sample",
        "basis": None,
    }
    if not s["spot"] or at + timedelta(minutes=15, seconds=40) > at.replace(
        hour=15, minute=30, second=0, microsecond=0
    ):
        return {**out, "state": "Outside window"}
    side = "CE" if s["direction"] == "BUY" else "PE"
    score = next(iter(s["scores"] or []), {})
    strike = score.get("strike") or round(s["spot"] / 50) * 50
    out["basis"] = "Rank 1" if score.get("strike") else "ATM proxy"
    pool = db.execute(
        """SELECT * FROM quotes WHERE name='NIFTY' AND strike=? AND side=? AND at BETWEEN ? AND ? ORDER BY at""",
        (strike, side, start, start + 20),
    ).fetchall()
    if not pool:
        return out
    explicit = re.search(r"explicit expiry (\d{4}-\d{2}-\d{2})", s.get("expiry") or "")
    expiry = (
        explicit[1]
        if explicit
        else str(
            choose_expiry(
                [
                    datetime.fromisoformat(r["expiry"]).date()
                    for r in pool
                    if r["at"] == pool[0]["at"]
                ],
                today=at.date(),
                now_t=at.time(),
                underlying="NIFTY",
                tp=p,
            ).expiry
        )
    )
    contract = next((r for r in pool if r["expiry"] == expiry), None)
    if not contract:
        return {**out, "state": "Unknown expiry"}
    token = contract["token"]
    out.update(token=token, contract=f"{strike:g} {side} / {expiry}")
    buy = point(db, token, start)
    if not buy or not buy["lot"]:
        return {**out, "state": "No fresh entry"}
    sell = point(db, token, buy["at"] + 900)
    if not sell:
        return {
            **out,
            "state": "Pending" if now.timestamp() < buy["at"] + 920 else "Missing exit",
        }
    a = fills.entry_fill(buy["ltp"], buy["bid"], buy["ask"], buy["age"], p)[0]
    b = fills.exit_fill(
        sell["bid"], sell["ltp"], sell["bid"], sell["ask"], sell["age"], "TIME", p
    )[0]
    qty = buy["lot"]
    fee = 2 * fills.brokerage(1, p)
    tax = fills.statutory_charges(a * qty, b * qty, fee, p)
    return {
        **out,
        "state": "Observed",
        "buy": a,
        "sell": b,
        "cost": round(fee + tax, 2),
        "net": fills.net_pnl((b - a) * qty, fee, tax),
    }


def compare(books):
    groups = defaultdict(lambda: defaultdict(list))
    for label, b in books.items():
        for s in b["signals"]:
            key = (
                local(s["at"]).strftime("%Y-%m-%d %H:%M"),
                s["strategy"],
                s["direction"],
            )
            groups[key][label].append(s)
    result = []
    for (at, strategy, side), group in sorted(groups.items(), reverse=True):
        row = {"at": at, "strategy": strategy, "side": side}
        for name in BOOKS:
            hits = group[name]
            if len(hits) != 1:
                row[name] = (
                    "Ambiguous" if hits else ("Absent" if name in books else "Offline")
                )
                continue
            s = hits[0]
            t = s["trade"]
            row[name] = (
                (t["symbol"] + " / " + ("Open" if t["open"] else str(t["net"])))
                if t
                else s["code"] or s["status"]
            )
        result.append(row)
    return result


def analyse(db, books, now):
    output = {}
    for label, b in books.items():
        signals = {s["id"]: s for s in b["signals"]}
        trades = [
            trade_stats(db, t, signals.get(t["signal"]), now) for t in b["positions"]
        ]
        skips = [
            missed(db, s, now)
            for s in signals.values()
            if s["status"] == "SKIPPED" and not s["trade"]
        ]
        reasons = defaultdict(list)
        for s in skips:
            reasons[s["code"]].append(s["net"])
        buckets = []
        for code, values in reasons.items():
            obs = [v for v in values if v is not None]
            buckets.append(
                {
                    "code": code,
                    "total": len(values),
                    "priced": len(obs),
                    "wins": sum(v > 0 for v in obs),
                    "net": round(sum(obs), 2) if obs else None,
                }
            )
        fallback = [t for t in trades if t["fallback"]]
        output[label] = {
            "metrics": metrics(trades),
            "signals": len(signals),
            "fallback": metrics(fallback),
            "trades": trades,
            "skipped": skips,
            "reasons": buckets,
            "cycle": b["cycle"],
            "evaluated": b["evaluated"],
            "guards": b["guards"],
            "gates": b["gates"],
            "profile": b["profile"],
        }
    return output


def walk(days, train=20, test=5):
    """Select by past net only, freeze for each following non-overlapping block."""
    folds = []
    for i in range(train, len(days) - test + 1, test):
        history = days[i - train : i]
        future = days[i : i + test]

        def total(window, name):
            return round(sum(d[name] for d in window), 2)

        winner = max(BOOKS, key=lambda k: total(history, k))
        out = total(future, winner)
        baseline = total(future, BOOKS[0])
        folds.append(
            {
                "train_from": history[0]["day"],
                "train_to": history[-1]["day"],
                "pick": winner,
                "start": future[0]["day"],
                "end": future[-1]["day"],
                "net": out,
                "original": baseline,
                "delta": round(out - baseline, 2),
            }
        )
    return {"days": len(days), "needed": train + test, "folds": folds}
