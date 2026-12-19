"""Additional research-only setups and the original candidate screening groups."""
from datetime import time
from math import isfinite

from app.strategies.replacements import (
    AfternoonContinuation, Candidate, FailedGapDown, LowerHigh, PriorCloseLoss, extremes,
)
from app.strategies.strategies import SIDES


class RangeExpansion(Candidate):
    """Replace the one-minute flip with a strong close outside a contracting range."""
    name = "RANGE_EXPANSION"
    start, end = time(10, 20), time(13, 30)

    def setup(self, b, indicators):
        low, high = extremes(b[-7:-1])
        old_low, old_high = extremes(b[-13:-7])
        bar = b[-1]
        width = bar["high"] - bar["low"]
        if high - low >= old_high - old_low or width <= 0:
            return None
        for _, sign, _ in SIDES:
            edge = high if sign == 1 else low
            if sign * (bar["close"] - edge) > 0 and sign * (bar["close"] - bar["open"]) >= width * .6:
                return sign, low if sign == 1 else high


class MeanReclaim(Candidate):
    """Recover the session average after a sustained excursion and a two-bar reversal."""
    name = "MEAN_RECLAIM"
    start = time(10, 0)

    def setup(self, b, indicators):
        mean = indicators.get("vwap")
        if not mean or not isfinite(mean):
            return None
        low, high = extremes(b[-3:])
        for _, sign, _ in SIDES:
            if (all(sign * (x["close"] - mean) < 0 for x in b[-4:-1])
                    and sign * (b[-1]["close"] - mean) > 0
                    and sign * (b[-1]["close"] - b[-2]["close"]) > 0
                    and sign * (b[-2]["close"] - b[-3]["close"]) > 0):
                return sign, low if sign == 1 else high


class FailedOpeningBreak(Candidate):
    """Put when a close above the opening range is immediately rejected."""
    name = "FAILED_OPENING_BREAK"

    def setup(self, b, indicators):
        low, high = extremes(b[:3])
        if (b[-2]["close"] > high and b[-1]["close"] < high
                and b[-1]["close"] < b[-2]["low"] and b[-1]["close"] > low):
            return -1, extremes(b[-2:])[1]


class PriorHighRejection(Candidate):
    """Put after a sweep of the previous session high, with follow-through."""
    name = "PRIOR_HIGH_REJECTION"
    NEEDS_PREV_SESSION = True
    start, end = time(9, 35), time(14, 0)

    def setup(self, b, indicators):
        level = self._prev.high
        if (b[-3]["close"] < level < b[-2]["high"] and b[-2]["close"] < level
                and b[-1]["close"] < b[-2]["low"]):
            return -1, extremes(b[-2:])[1]


class GapFailure(Candidate):
    """Put on the first loss of the opening low after a gap up."""
    name = "GAP_FAILURE"
    NEEDS_PREV_SESSION = True
    start, end = time(9, 35), time(10, 30)

    def setup(self, b, indicators):
        level = b[0]["low"]
        if (b[0]["open"] > self._prev.close + 20 and b[-1]["close"] < level
                and all(x["close"] >= level for x in b[1:-1])):
            return -1, extremes(b[-3:])[1]


class OpeningDrive(Candidate):
    """Enter once after a directional first half hour. Stop at its midpoint."""
    name = "OPENING_DRIVE"
    start = end = time(9, 45)

    def setup(self, b, indicators):
        low, high = extremes(b)
        move = b[-1]["close"] - b[0]["open"]
        if abs(move) >= .60 * (high - low) > 0:
            return (1 if move > 0 else -1), (high + low) / 2


class MiddayReversal(Candidate):
    """At 12:15 trade a rejection of the morning extreme through its midpoint."""
    name = "MIDDAY_REVERSAL"
    start = end = time(12, 15)

    def setup(self, b, indicators):
        low, high = extremes(b[:27])
        midday_low, midday_high = extremes(b[27:])
        mid = (high + low) / 2
        if midday_low < low and b[-1]["close"] > mid > b[26]["close"]:
            return 1, midday_low
        if midday_high > high and b[-1]["close"] < mid < b[26]["close"]:
            return -1, midday_high


class PriorLowBreak(Candidate):
    """Put on a confirmed loss of yesterday's low after opening inside its range."""
    name = "PRIOR_LOW_BREAK"
    NEEDS_PREV_SESSION = True
    start, end = time(9, 35), time(11, 25)

    def setup(self, b, indicators):
        level = self._prev.low
        if (level < b[0]["open"] < self._prev.high and b[-3]["close"] >= level
                and b[-1]["close"] < b[-2]["close"] < level):
            return -1, extremes(b[-3:])[1]


class LateBreakdown(Candidate):
    """Put on the first close below the pre-14:00 low, with a half-hour stop."""
    name = "LATE_BREAKDOWN"
    start, end = time(14, 5), time(14, 45)

    def setup(self, b, indicators):
        level = extremes(b[:57])[0]
        if b[-1]["close"] < level and all(bar["close"] >= level for bar in b[57:-1]):
            return -1, extremes(b[-7:-1])[1]


class MorningRangeLoss(Candidate):
    """Break the first hour low from inside the range, after a quiet retest."""
    name = "MORNING_RANGE_LOSS"
    start = time(10, 25)

    def setup(self, b, indicators):
        low, high = extremes(b[:12])
        if (b[-1]["close"] < low <= b[-2]["close"] < low + (high - low) / 4
                and b[-1]["close"] < b[-1]["open"]):
            return -1, extremes(b[-4:])[1]


class OpeningRecovery(Candidate):
    """A weak opening quarter hour recovers its high before 11:00."""
    name = "OPENING_RECOVERY"
    start, end = time(9, 35), time(10, 55)

    def setup(self, b, indicators):
        low, high = extremes(b[:3])
        if (b[2]["close"] < (low + high) / 2 and b[-2]["close"] <= high < b[-1]["close"]
                and b[-1]["close"] > b[-1]["open"]):
            return 1, extremes(b[-4:])[0]


class FailedRally(Candidate):
    """An early rally completely retraces and closes below the session open."""
    name = "FAILED_RALLY"
    start = time(9, 40)

    def setup(self, b, indicators):
        level = b[0]["open"]
        if (b[2]["close"] > level + 30 and b[-1]["close"] < level
                and all(x["close"] >= level for x in b[3:-1])):
            return -1, extremes(b[-4:])[1]


class CloseReclaim(Candidate):
    """Recover the prior close after opening below it, confirmed by two closes."""
    name = "CLOSE_RECLAIM"
    NEEDS_PREV_SESSION = True
    start, end = time(9, 35), time(11, 25)

    def setup(self, b, indicators):
        level = self._prev.close
        if (b[0]["open"] < level and b[-3]["close"] <= level < b[-2]["close"] < b[-1]["close"]):
            return 1, extremes(b[-4:])[0]


class InsideRangeBreak(Candidate):
    """Put below the first 30 minutes after a smaller, fully nested half hour."""
    name = "INSIDE_RANGE_BREAK"
    start, end = time(10, 20), time(11, 25)

    def setup(self, b, indicators):
        low, high = extremes(b[:6])
        inner_low, inner_high = extremes(b[6:12])
        if low < inner_low and inner_high < high and b[-1]["close"] < inner_low <= b[-2]["close"]:
            return -1, inner_high


class OpeningReversal(Candidate):
    """Put below the entire first 15 minutes after an upside opening drive."""
    name = "OPENING_REVERSAL"
    start, end = time(9, 35), time(11, 25)

    def setup(self, b, indicators):
        low, high = extremes(b[:3])
        if (b[2]["close"] > (high + low) / 2 and b[-1]["close"] < low <= b[-2]["close"]
                and b[-1]["close"] < b[-1]["open"]):
            return -1, extremes(b[-4:])[1]


class AfternoonRecovery(Candidate):
    """Buy a call as an afternoon range forms and breaks in the morning's upper half."""
    name = "AFTERNOON_RECOVERY"
    start, end = time(12, 20), time(14, 15)

    def setup(self, b, indicators):
        low, high = extremes(b[-7:-1])
        bottom, top = extremes(b[:27])
        if (low > (top + bottom) / 2 and high - low < (top - bottom) / 3
                and b[-1]["close"] > high and b[-1]["close"] > b[-1]["open"]):
            return 1, low


# Research comparisons never change user flags.
REPLACEMENTS = {
    "SUPERTREND_EMA": RangeExpansion,
    "VWAP_EMA_PULLBACK": MeanReclaim,
    "ORB_BREAKOUT": FailedOpeningBreak,
    "PIVOT_BOUNCE": PriorHighRejection,
    "FIRST_CANDLE_BREAKOUT": GapFailure,
    "CPR_VWAP": AfternoonContinuation,
}

SECOND_ROUND = {
    "SUPERTREND_EMA": (OpeningDrive, FailedGapDown),
    "VWAP_EMA_PULLBACK": (LowerHigh, MiddayReversal),
    "ORB_BREAKOUT": (PriorLowBreak, LateBreakdown),
}

THIRD_ROUND = {
    "ORB_BREAKOUT": (MorningRangeLoss,),
    "VWAP_EMA_PULLBACK": (OpeningRecovery, CloseReclaim),
    "PIVOT_BOUNCE": (FailedRally,),
}

FOURTH_ROUND = {
    "ORB_BREAKOUT": (InsideRangeBreak, OpeningReversal),
    "VWAP_EMA_PULLBACK": (AfternoonRecovery,),
    "PIVOT_BOUNCE": (PriorCloseLoss,),
}
