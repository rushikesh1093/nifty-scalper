"""Observation only. No access to order handling or position updates."""
import asyncio
import json
import logging
import math
import os
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from app.db.models.paper_trade import PaperPosition, TradingMode
from app.services.trading import fills

PM = "AFTERNOON_CONTINUATION"
SPOT = "26000"
POLICY = "PM_REGULAR_2R_STALL_15_V1"
log = logging.getLogger(__name__)


def utc(t):
    # The shadow SQLite ledger stores naive UTC.
    return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc)


def eligible(pos):
    return (pos.run_id == "PAPER" and pos.mode == TradingMode.PAPER
            and pos.strategy_name == PM and pos.underlying == "NIFTY"
            and (pos.entry_indicators or {}).get("trial_retry", False) is False)


def ticks(token, start, end):
    # Independent read-only connection. Never borrow the trading connection pool.
    import psycopg2
    from app.core.config import settings as cfg

    with closing(psycopg2.connect(
        host=cfg.POSTGRES_HOST, port=cfg.POSTGRES_PORT, dbname=cfg.POSTGRES_DB,
        user=cfg.POSTGRES_USER, password=cfg.POSTGRES_PASSWORD, connect_timeout=3,
        options="-c default_transaction_read_only=on -c statement_timeout=6000",
    )) as db, db.cursor() as cursor:
        cursor.execute("""
            SELECT timestamp, token, exchange_ts, ltp, best_bid, best_ask, best_bid_qty
            FROM ticks WHERE token IN (%s, %s) AND timestamp >= %s AND timestamp < %s
            ORDER BY timestamp, id
        """, (SPOT, token, start, end))
        yield from cursor


def observe(pos, end, rows, p):
    """Replay in receive order. No late tick can rewrite a completed minute."""
    start = utc(pos.entry_time)
    risk = round(pos.actual_entry - pos.initial_stop_loss, 2)
    trigger = round(pos.actual_entry + 2 * risk, 2)
    first = start.replace(second=0, microsecond=0)
    minute = timedelta(minutes=1)
    bars, quotes, latest = {}, {}, {}
    for ts, token, exchange, price, bid, ask, depth in rows:
        ts = utc(ts)
        if not start <= ts < end or token not in (SPOT, pos.token):
            continue
        if not exchange or not price or not math.isfinite(price) or price <= 0:
            continue
        age = ts.timestamp() - exchange / 1000
        bucket = ts.replace(second=0, microsecond=0)
        if (not 0 <= age <= p.stale_tick_seconds or exchange < latest.get(token, 0)
                or exchange < max(start, bucket).timestamp() * 1000):
            continue
        latest[token] = exchange
        bar = bars.setdefault(bucket, {})
        if token == SPOT:
            bar.setdefault("open", price)
            bar["close"] = price
        else:
            bar["premium"] = price
            if (bucket not in quotes and depth and depth >= pos.quantity
                    and fills.quote_valid(bid, ask, age, p)):
                quotes[bucket] = (ts, exchange, price, bid, ask, depth, age)

    result = dict(trigger=trigger, missing_minutes=0, armed=False, signal=None, experiment=None)
    high = pos.actual_entry
    last = first
    previous = None
    window = []
    at = first
    while at + minute <= end:
        bar = bars.get(at, {})
        if "close" not in bar or "premium" not in bar:
            result["missing_minutes"] += 1
            high, last, previous, window = pos.actual_entry, at + minute, None, []
            result["armed"] = False
            at += minute
            continue

        price = bar["premium"]
        if price > high:
            high, last = price, at
        result["armed"] = high >= trigger
        # A partial entry minute can arm, but cannot form a full spot candle.
        if at >= start:
            window.append(bar)
        at += minute
        if at.minute % 5:
            continue
        if len(window) != 5:
            window = []
            continue
        opening = window[0]["open"]
        adverse = bar["close"] < opening if pos.option_type == "CE" else bar["close"] > opening
        window = []
        if (high >= trigger and at - minute - last >= 15 * minute and adverse
                and previous is not None and price < previous and at < end):
            result["signal"] = dict(time=at.isoformat(), peak=high, peak_minute=last.isoformat(),
                                    spot_open=opening, spot_close=bar["close"],
                                    previous_premium=previous, premium=price)
            # Require a real, fresh, covered bid in the execution minute.
            # Never substitute an LTP fill or chase a later signal.
            if at in quotes:
                ts, exchange, ltp, bid, ask, depth, age = quotes[at]
                sell, source = fills.exit_fill(ltp, ltp, bid, ask, age, "MARK", p)
                qty = pos.quantity
                gross = round((sell - pos.actual_entry) * qty, 2)
                brokerage = 2 * fills.brokerage(pos.lots, p)
                charges = fills.statutory_charges(pos.actual_entry * qty, sell * qty, brokerage, p)
                result["experiment"] = dict(
                    time=ts.isoformat(), exchange_ms=exchange, bid=bid, ask=ask, depth=depth,
                    age_s=round(age, 3), fill=sell, source=source, gross=gross,
                    brokerage=brokerage, charges=charges, net=fills.net_pnl(gross, brokerage, charges),
                )
            return result
        previous = price
    return result


def compare(pos, now, p, old=None):
    start = utc(pos.entry_time)
    end = now if pos.is_open else utc(pos.exit_time)
    actual = None if pos.is_open else dict(time=end.isoformat(), fill=pos.actual_exit,
                                           net=pos.net_pnl, reason=pos.exit_reason)
    row = dict(id=pos.id, symbol=pos.symbol, entry_time=start.isoformat(), entry=pos.actual_entry,
               quantity=pos.quantity, actual=actual, delta=None, updated=now.isoformat(),
               final=not pos.is_open and now >= end + timedelta(seconds=60))
    if (pos.partial_closed or pos.option_type not in ("CE", "PE") or not pos.initial_stop_loss
            or not 0 < pos.initial_stop_loss < pos.actual_entry or pos.quantity <= 0):
        return dict(row, state="Unsupported position")
    # Freeze the first observation across refreshes and restarts. A concurrent
    # actual exit at or before the simulated fill always takes precedence.
    saved = (old or {}).get("experiment")
    if saved and datetime.fromisoformat(saved["time"]) < end:
        row.update({k: old[k] for k in ("experiment", "signal", "missing_minutes", "trigger", "armed")})
    else:
        row.update(observe(pos, end, ticks(pos.token, start, end), p))
    if row["experiment"]:
        row["state"] = "Awaiting actual exit" if pos.is_open else "Paired"
        if actual and actual["net"] is not None:
            row["delta"] = round(row["experiment"]["net"] - actual["net"], 2)
    elif row["signal"]:
        row["state"] = "No covered quote"
    elif pos.is_open:
        row["state"] = "Armed" if row["armed"] else "Monitoring"
    else:
        row["state"] = "Incomplete data" if row["missing_minutes"] else "No signal"
    return row


def save(path, data):
    temp = tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf8")
    try:
        with temp:
            json.dump(data, temp, allow_nan=False)
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


async def refresh(rc, path, now):
    if path.is_symlink():
        raise ValueError("Expected private comparison file")
    if path.exists():
        data = json.loads(path.read_text(encoding="utf8"))
        if data["policy"] != POLICY:
            raise ValueError("Unexpected comparison policy")
    else:
        data = dict(policy=POLICY, since=now.isoformat(), rows={})
        save(path, data)
    since = datetime.fromisoformat(data["since"])
    async with rc.sessions() as db:
        positions = (await db.scalars(select(PaperPosition).where(
            PaperPosition.run_id == "PAPER", PaperPosition.mode == TradingMode.PAPER,
            PaperPosition.underlying == "NIFTY", PaperPosition.strategy_name == PM,
            PaperPosition.entry_time >= since,
        ).order_by(PaperPosition.id.desc()))).all()
    rows = data["rows"]
    for pos in positions:
        if not eligible(pos):
            continue
        key = f"{pos.id}/{utc(pos.entry_time).isoformat()}"
        old = rows.get(key)
        if old and old["final"]:
            continue
        if old and pos.is_open:
            checked = datetime.fromisoformat(old["updated"])
            # Recheck once the execution minute has fully flushed to the archive.
            if old.get("experiment") or (int(checked.timestamp()) // 300 == int(now.timestamp()) // 300
                                         and checked.minute % 5 != 0 and checked.second >= 5):
                continue
        rows[key] = await asyncio.to_thread(compare, pos, now, rc.params.current(), old)
        save(path, data)
    return dict(policy=POLICY, since=data["since"], updated=now.isoformat(),
                recent=sorted(rows.values(), key=lambda r: r["entry_time"], reverse=True)[:20])


async def monitor(state, rc, path):
    while True:
        try:
            state.stall = await refresh(rc, path, datetime.now(timezone.utc))
        except Exception as exc:
            # A missing archive or disk error must never stop the Shadow worker.
            log.warning("Shadow observation unavailable (%s)", type(exc).__name__)
            state.stall = dict(policy=POLICY, error="Comparison unavailable")
        await asyncio.sleep(30)
