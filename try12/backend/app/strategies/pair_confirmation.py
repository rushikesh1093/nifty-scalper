"""Paper-only entry confirmations applied before the strategy publishes a signal."""

from dataclasses import replace
from datetime import time, timedelta

import numpy as np

from app.services.market_data.timestamps import try_normalize_candle_timestamp
from app.services.trading.exit_plan import ExitPlan
from app.strategies.indicators import resample, supertrend


def confirmation_time(today):
    if len(today) < 15:
        return None
    end = try_normalize_candle_timestamp(today[-1]["timestamp"])
    if not end:
        return None
    at = end + timedelta(minutes=1)
    if any(
        try_normalize_candle_timestamp(b["timestamp"]) != at - timedelta(minutes=i)
        for i, b in enumerate(reversed(today[-15:]), 1)
    ):
        return None
    return at


def midday_burst(plan: ExitPlan, today):
    at = confirmation_time(today)
    if not at or not time(12, 15) <= at.time() <= time(13, 30):
        return None
    risk = plan.sign * (plan.spot_entry - plan.spot_stop)
    if risk <= 0:
        return None
    return replace(
        plan,
        target_r=2.5,
        spot_target=round(plan.spot_entry + plan.sign * 2.5 * risk, 2),
        exit_at=(at + timedelta(minutes=90)).strftime("%H:%M"),
    )


def aligned_pullback(plan: ExitPlan, today, history, *, require_follow_through=True, forward_trio=False):
    at = confirmation_time(today)
    if not at:
        return None
    if at.time() < time(11, 30):
        return confirm_trend(plan, history, at, require_follow_through=require_follow_through)
    if not forward_trio or not time(12, 15) <= at.time() <= time(14, 15):
        return None
    from app.services.trading.regime_v2 import classify_v2
    if classify_v2(today, history).vol != "NORMAL":
        return None
    plan = confirm_trend(plan, history, at, require_follow_through=require_follow_through)
    if not plan:
        return None
    if plan.sign > 0:
        stop = max(plan.spot_stop, min(b["low"] for b in today[-5:]) - 1)
    else:
        stop = min(plan.spot_stop, max(b["high"] for b in today[-5:]) + 1)
    plan = replace(plan, spot_stop=round(stop, 2))
    return None if plan.validate() else plan


def confirm_trend(plan: ExitPlan, history, at, *, require_follow_through=True):
    """Confirm a pullback from five-minute bars at the supplied close."""
    bars = resample(history, 5)
    if len(bars) < 15 or bars[-1]["end"] != at:
        return None
    side = plan.sign
    st = supertrend(
        *[
            np.asarray([b[k] for b in bars], dtype=float)
            for k in ("high", "low", "close")
        ],
        10,
        3.0,
    )
    if not np.isfinite(st.supertrend[-1]) or st.direction[-1] != side:
        return None
    if require_follow_through and side * (plan.spot_entry - bars[-2]["close"]) <= 0:
        return None
    line = round(float(st.supertrend[-1]), 2)
    stop = max(plan.spot_stop, line) if side > 0 else min(plan.spot_stop, line)
    return (
        replace(plan, spot_stop=stop) if side * (plan.spot_entry - stop) > 0 else None
    )
