"""Offline only. Confirm a setup on a closed minute, recheck risk at next open."""

from collections import Counter
from datetime import time

import numpy as np

from app.research import sim
from app.research.budget_history import ONE
from app.services.trading.exit_plan import ExitPlan
from app.services.trading.regime_v2 import classify_v2
from app.services.trading.strategy_runner import ATR_MIN_NIFTY
from app.strategies.indicators import atr, ema

RULES = ("Compression", "Sweep", "Pullback")
RETEST_RULES = ("MomentumRetest", "EMARetest")


def triggers(bars, i, fast, slow):
    bar, prior = bars[i - 1], bars[i - 2]
    px = bar["close"]
    zone = bars[i - 6 : i - 1]
    high, low = max(b["high"] for b in zone), min(b["low"] for b in zone)
    # Require a genuinely narrow base relative to the previous 20 one-minute ranges.
    width = sum(b["high"] - b["low"] for b in bars[i - 26 : i - 6]) / 20
    if high - low <= 1.75 * width and (px > high or px < low):
        yield "Compression", 1 if px > high else -1, low if px > high else high
    base = bars[i - 16 : i - 1]
    high, low = max(b["high"] for b in base), min(b["low"] for b in base)
    if bar["low"] < low < px and px > bar["open"]:
        yield "Sweep", 1, bar["low"]
    if bar["high"] > high > px and px < bar["open"]:
        yield "Sweep", -1, bar["high"]
    if (
        fast[i - 2] > slow[i - 2] > slow[i - 6]
        and prior["low"] <= fast[i - 2]
        and px > max(prior["high"], fast[i - 1])
    ):
        yield "Pullback", 1, min(prior["low"], bar["low"])
    if (
        fast[i - 2] < slow[i - 2] < slow[i - 6]
        and prior["high"] >= fast[i - 2]
        and px < min(prior["low"], fast[i - 1])
    ):
        yield "Pullback", -1, max(prior["high"], bar["high"])


def make_plan(name, sign, level, close, opening, at):
    stop = round(level - 0.5 * sign, 2)
    risk = round(sign * (close - stop), 2)
    if not 6 <= risk <= 14:
        return None
    plan = ExitPlan(
        strategy=name,
        side="BUY" if sign > 0 else "SELL",
        spot_entry=close,
        spot_stop=stop,
        spot_target=round(close + sign * 3 * risk, 2),
        target_r=3,
        min_spot_risk=6,
        exit_at=(at + 45 * ONE).strftime("%H:%M"),
    ).at_fill(opening)
    if plan and round(abs(plan.spot_entry - stop), 2) <= 14:
        return plan


def scan(session):
    bars = session.candles
    high, low, close = (
        np.array([b[k] for b in bars], dtype=float) for k in ("high", "low", "close")
    )
    fast, slow, ranges = ema(close, 9), ema(close, 21), atr(high, low, close)
    seen = Counter()
    for i in range(30, len(bars)):
        at = bars[i]["timestamp"]
        if at.time() > time(14, 15) or sim._blocked(at.time()):
            continue
        if at - bars[0]["timestamp"] != i * ONE or not ranges[i - 1] >= ATR_MIN_NIFTY:
            continue
        for name, sign, level in triggers(bars, i, fast, slow):
            if seen[name] >= 2:
                continue
            plan = make_plan(
                name, sign, level, bars[i - 1]["close"], bars[i]["open"], at
            )
            if plan:
                seen[name] += 1
                yield {
                    "at": at,
                    "idx": i,
                    "name": name,
                    "spot": bars[i]["open"],
                    "plan": plan.to_dict(),
                }


def delayed(signal, session, tail):
    """One chance within 15 minutes. Discard a spent or invalidated parent signal."""
    parent = ExitPlan.from_dict(signal["plan"])
    bars, j = session.candles, signal["idx"]
    assert bars[j]["timestamp"].isoformat() == signal["at"]
    if parent.strategy == "EMA_RSI_PULLBACK_15M":
        if classify_v2(bars[:j], (tail + bars[:j])[-500:]).vol == "LOW":
            return
        name = "EMARetest"
    elif parent.strategy == "MOMENTUM_BURST":
        name = "MomentumRetest"
    else:
        raise ValueError(parent.strategy)
    long = parent.sign > 0
    for i in range(j + 1, min(j + 16, len(bars))):
        at = bars[i]["timestamp"]
        if sim._blocked(at.time()) or at - bars[j]["timestamp"] != (i - j) * ONE:
            return
        prev, bar = bars[i - 2], bars[i - 1]
        adverse, favourable = ("low", "high") if long else ("high", "low")
        if parent.sign * (bar[adverse] - parent.spot_stop) <= 0:
            return
        if (
            parent.spot_target
            and parent.sign * (bar[favourable] - parent.spot_target) >= 0
        ):
            return
        if i < j + 2 or parent.sign * (prev["close"] - prev["open"]) >= 0:
            continue
        if parent.sign * (bar["close"] - prev[favourable]) <= 0:
            continue
        level = (min if long else max)(prev[adverse], bar[adverse])
        opening = bars[i]["open"]
        plan = make_plan(name, parent.sign, level, bar["close"], opening, at)
        if (
            plan
            and parent.sign * (opening - parent.spot_stop) > 0
            and (
                not parent.spot_target
                or parent.sign * (opening - parent.spot_target) < 0
            )
        ):
            yield {
                "at": at,
                "idx": i,
                "name": name,
                "spot": opening,
                "plan": plan.to_dict(),
                "parent": signal["at"],
            }
            return
