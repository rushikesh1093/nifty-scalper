"""Candidate changes for the two existing strategies. Only imported in offline studies."""

from dataclasses import replace
from datetime import time, timedelta

from app.core.paper_budget import STRATEGIES
from app.services.market_data.timestamps import try_normalize_candle_timestamp
from app.services.trading.exit_plan import ExitPlan
from app.services.trading.regime_v2 import classify_v2
from app.strategies.pair_confirmation import aligned_pullback, midday_burst

EMA, MOM = STRATEGIES
RULES = {MOM: ("settled", "normal", "midday"), EMA: ("swing", "range", "trend")}
TRAILS = ("aligned", "confirmed")


def revised(plan: ExitPlan, rule, today, history):
    """Use completed bars exclusively. Returns the plan before the next fill."""
    if rule == "current":
        return plan
    if rule not in RULES[plan.strategy] and not (
        plan.strategy == EMA and rule in TRAILS
    ):
        raise ValueError(rule)
    end = try_normalize_candle_timestamp(today[-1]["timestamp"]) if today else None
    if len(today) < 15 or not end:
        return None
    at = end + timedelta(minutes=1)
    side = plan.sign
    if at - timedelta(minutes=15) != try_normalize_candle_timestamp(
        today[-15]["timestamp"]
    ):
        return None
    if plan.strategy == MOM:
        # Continuation after the opening hour, in ordinary volatility, or after lunch.
        if rule == "settled" and at.time() < time(10, 30):
            return None
        if rule == "normal" and classify_v2(today, history).vol != "NORMAL":
            return None
        if rule == "midday":
            return midday_burst(plan, today)
        stop = plan.spot_stop
        target_r, minutes = {"settled": (2, 90), "normal": (2.5, 120)}[rule]
    else:
        if rule in TRAILS:
            return aligned_pullback(
                plan, today, history, require_follow_through=rule == "confirmed"
            )
        # Reclaim needs a directional trigger candle. Stop beyond that candle's extreme.
        bar = today[-15:]
        if side * (bar[-1]["close"] - bar[0]["open"]) <= 0:
            return None
        regime = classify_v2(today, history)
        if rule == "range" and regime.or_side != "INSIDE":
            return None
        if rule == "trend" and regime.or_side != ("ABOVE" if side > 0 else "BELOW"):
            return None
        stop = (
            min(b["low"] for b in bar) - 0.5
            if side > 0
            else max(b["high"] for b in bar) + 0.5
        )
        stop = round(
            max(stop, plan.spot_stop) if side > 0 else min(stop, plan.spot_stop), 2
        )
        target_r, minutes = {"swing": (2, 120), "range": (2, 60), "trend": (2.5, 120)}[
            rule
        ]
    risk = side * (plan.spot_entry - stop)
    if risk <= 0:
        return None
    return replace(
        plan,
        spot_stop=stop,
        target_r=target_r,
        spot_target=round(plan.spot_entry + side * risk * target_r, 2),
        exit_at=(at + timedelta(minutes=minutes)).strftime("%H:%M"),
    )
