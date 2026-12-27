"""Retrospective Study projections. Never publish signals or mutate market state."""
from datetime import datetime, time, timedelta
from math import isfinite

from sqlalchemy import func, select

from app.db.models.market_study import IntradayMarketFeature as Feature
from app.db.models.ohlc import OHLC
from app.db.models.paper_trade import PaperPosition as Position
from app.db.models.tick import Tick
from app.services.market_data.candle_quality import GAP_SECONDS
from app.services.market_data.timestamps import IST
from app.services.market_data.study_inputs import unavailable

MINUTE = timedelta(minutes=1)


def positive(value):
    return value if value and value > 0 and isfinite(value) else None


def traps(bars, start, gaps):
    """Six complete five-minute bars, a break and a close back inside."""
    events = []
    for i in range(30, len(bars) - 9, 5):
        window = bars[i-30:i+10]
        if None in window:
            continue
        prior, breakout, follow = window[:30], window[34].close, window[39].close
        low, high = min(b.low for b in prior), max(b.high for b in prior)
        if not low <= follow <= high or low <= breakout <= high:
            continue
        bull = breakout > high
        at = start + (i+5)*MINUTE
        end = at + 5*MINUTE
        quality = "unchecked" if gaps is None else (
            "gap" if any(a < end and b > at-35*MINUTE for a, b in gaps) else "observed")
        events.append(dict(kind="Bull" if bull else "Bear", level=high if bull else low,
                           breakout=breakout, reversal=follow, at=at, confirmed=end,
                           quality=quality))
    return events


def execution(p):
    """Recorded reference marks are distinct from simulated fills. Never infer missing fees."""
    from decimal import Decimal, ROUND_HALF_UP

    def money(x):
        return x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    fields = ("actual_entry", "actual_exit", "quantity", "original_quantity", "partial_exit_qty",
              "partial_exit_price", "gross_pnl", "brokerage", "statutory_charges", "net_pnl")
    values = {k: getattr(p, k, None) for k in fields}
    result = dict(**values, reconciled=None, computed_net=None, difference=None)
    if not p.exit_time or any(values[k] is None for k in (
            "actual_entry", "actual_exit", "quantity", "gross_pnl", "brokerage",
            "statutory_charges", "net_pnl")):
        return result
    partial = values["partial_exit_qty"] or 0
    if (partial and values["partial_exit_price"] is None) or (
            getattr(p, "partial_closed", False) and not partial):
        return result
    qty = p.quantity
    if qty <= 0 or partial < 0 or values["original_quantity"] not in (None, qty + partial):
        return result
    def dec(k):
        return Decimal(str(values[k]))
    gross = money((dec("actual_exit") - dec("actual_entry")) * qty)
    if partial:
        gross += money((dec("partial_exit_price") - dec("actual_entry")) * partial)
    net = money(gross - dec("brokerage") - dec("statutory_charges"))
    diff = money(net - dec("net_pnl"))
    result.update(computed_net=float(net), difference=float(diff),
                  reconciled=abs(diff) <= Decimal(".01") and abs(gross-dec("gross_pnl")) <= Decimal(".01"))
    return result


def analyze(start, count, candles, features, positions, gaps):
    bars = [None] * count
    for bar in candles:
        i = (bar.timestamp-start) // MINUTE
        if (0 <= i < count and bar.timestamp == start + i*MINUTE
                and all(isfinite(v) for v in (bar.high, bar.low, bar.open, bar.close))
                and 0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high):
            bars[i] = bar
    # Index volume is absent. Use the same equal-weight typical price for
    # every horizon. Suppress the average after a missing minute.
    means = [None]
    total = 0.
    for i, bar in enumerate(bars, 1):
        if bar is None:
            break
        total += (bar.high + bar.low + bar.close) / 3
        means.append(total/i)
    rows = []
    for f in features:
        elapsed = (f.snapshot_time-start) // MINUTE
        mean = means[elapsed] if 0 <= elapsed < len(means) else None
        spot = positive(f.spot_ltp)
        rows.append(dict(time=f.snapshot_time, spot=spot, mean=mean, unavailable=unavailable(f),
                         deviation=100*(spot/mean-1) if spot and mean else None,
                         pcr=positive(f.pcr_oi), rsi=f.rsi14 if f.rsi14 is not None and 0 <= f.rsi14 <= 100 else None,
                         vix=positive(f.vix_snapshot),
                         straddle=positive(f.atm_straddle_val), atm=f.atm_strike,
                         ce_iv=positive(f.atm_ce_iv), pe_iv=positive(f.atm_pe_iv)))
    events = traps(bars, start, gaps)
    trades = []
    for p in positions:
        before = next((r for r in reversed(rows) if r["time"] <= p.entry_time), None)
        # Link by the just-closed bar and option side, never by a later signal.
        event = next((e for e in events if e["at"] <= p.entry_time < e["at"]+MINUTE
                      and {"CE": "Bull", "PE": "Bear"}.get(p.option_type) == e["kind"]), None)
        trades.append(dict(id=p.id, strategy=p.strategy_name, symbol=p.symbol,
                           entry=p.entry_time, exit=p.exit_time, entry_reference=p.entry_price, execution=execution(p),
                           exit_reference=p.exit_price, reason=p.exit_reason, fill=p.exit_fill_source,
                           source=p.entry_fill_source, net=p.net_pnl, before=before, event=event))
    missing = [start+i*MINUTE for i, b in enumerate(bars) if b is None]
    return dict(day=start.date(), expected=count, missing=missing, snapshots=rows,
                gaps=None if gaps is None else [dict(start=a, end=b) for a, b in gaps],
                events=events, trades=trades,
                session_mean=means[-1] if not missing else None)


async def study_session(db, day, name, token, now):
    start = datetime.combine(day, time(9, 15), IST)
    close = start + 375*MINUTE
    count = max(0, min(375, (now-start)//MINUTE))
    end = start + count*MINUTE
    candles = (await db.scalars(select(OHLC).where(
        OHLC.token == token, OHLC.interval == "ONE_MINUTE",
        OHLC.timestamp >= start, OHLC.timestamp < end))).all()
    features = (await db.scalars(select(Feature).where(
        Feature.underlying == name, Feature.snapshot_time >= start,
        Feature.snapshot_time < close + MINUTE, Feature.snapshot_time <= now
    ).order_by(Feature.snapshot_time))).all()
    positions = (await db.scalars(select(Position).where(
        Position.underlying == name, Position.mode == "PAPER", Position.run_id == "PAPER",
        Position.entry_time >= start, Position.entry_time < close, Position.entry_time <= now
    ).order_by(Position.entry_time))).all()
    gaps = None
    # Only scan archived sessions. Return just the boundaries of receipt
    # silence, not the day's tick stream. Raw receipts do not prove admission.
    if now >= close and candles:
        times = select(Tick.timestamp.label("ts"),
                       func.lag(Tick.timestamp).over(order_by=Tick.timestamp).label("prev")
                       ).where(Tick.token == token, Tick.timestamp >= start,
                               Tick.timestamp < close).subquery().c
        spans = (await db.execute(select(times.prev, times.ts).where(
            times.prev.is_(None) | (times.ts-times.prev >= timedelta(seconds=GAP_SECONDS))
        ).order_by(times.ts))).all()
        if spans:
            last = await db.scalar(select(func.max(Tick.timestamp)).where(
                Tick.token == token, Tick.timestamp >= start, Tick.timestamp < close))
            gaps = [(a or start, b) for a, b in spans
                    if b-(a or start) >= timedelta(seconds=GAP_SECONDS)]
            if close-last >= timedelta(seconds=GAP_SECONDS):
                gaps.append((last, close))
    return analyze(start, count, candles, features, positions, gaps)
