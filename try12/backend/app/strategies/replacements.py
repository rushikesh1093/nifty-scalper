"""Experimental NIFTY strategies. Only the four paper replacements are registered."""
from datetime import time
from math import isfinite

from app.runtime.context import params, trading_day
from app.services.trading.exit_plan import ExitPlan
from app.strategies.names import StrategyName
from app.strategies.strategies import SIDES, _OncePerDay, _continuous


def extremes(bars):
    return min(b["low"] for b in bars), max(b["high"] for b in bars)


class Candidate(_OncePerDay):
    """One filled trade per session. Each setup returns direction and a structural stop."""
    sl_pct, target_pct = 0.20, 0.40
    start, end = time(9, 45), time(11, 25)
    target_r = 2.0
    NEEDS_PREV_SESSION = False

    def set_prev_session(self, for_day, levels, reason=None):
        self._levels_day, self._prev = for_day, levels

    def prev_session_problem(self):
        if getattr(self, "_levels_day", None) != trading_day() or not self._prev:
            return "Previous session unavailable"
        return None

    async def evaluate(self, candles, indicators):
        if self.open_positions or self._traded_day == trading_day():
            return None
        bars = self._ready(candles)
        if not bars or not self.start <= bars[-1]["end"].time() <= self.end:
            return None
        day = trading_day()
        today = [b for b in bars if b["start"].date() == day]
        if not today or today[0]["start"].time() != time(9, 15) or not _continuous(today, len(today)):
            return None
        if self.NEEDS_PREV_SESSION and self.prev_session_problem():
            return None
        setup = self.setup(today, indicators)
        if setup is None:
            return None
        if self.name == StrategyName.AFTERNOON_CONTINUATION.value and params().forward_trio:
            from app.services.trading.regime_v2 import classify_v2
            if self.underlying != "NIFTY" or classify_v2(candles, self.history or candles).vol not in ("LOW", "NORMAL"):
                return None
        sign, boundary = setup
        side, _, direction = SIDES[0 if sign == 1 else 1]
        price = today[-1]["close"]
        # Two index points beyond the swing. Skip tight stops and invalid geometry.
        stop = round(boundary - sign * 2, 2)
        risk = round(sign * (price - stop), 2)
        if not isfinite(risk) or risk < 20 or stop <= 0:
            return None
        target = round(price + sign * self.target_r * risk, 2) if self.target_r else None
        plan = ExitPlan(strategy=self.name, side=side, spot_entry=price, spot_stop=stop,
                        min_spot_risk=20, target_r=self.target_r, spot_target=target)
        return self._plan_signal(direction, price, indicators,
                                 f"{self.name} {side} swing {boundary:.2f}", plan)


class AfternoonContinuation(Candidate):
    """Put on a downside break of a quiet half hour below the morning midpoint."""
    name = StrategyName.AFTERNOON_CONTINUATION.value
    target_r = None
    start, end = time(12, 20), time(14, 15)

    def setup(self, b, indicators):
        low, high = extremes(b[-7:-1])
        bottom, top = extremes(b[:27])  # 09:15 to 11:30
        if (high < (top + bottom) / 2 and high - low < (top - bottom) / 3
                and b[-1]["close"] < low and b[-1]["close"] < b[-1]["open"]):
            return -1, high


class FailedGapDown(Candidate):
    """Buy a call when an opening gap below yesterday's low closes back inside."""
    name = StrategyName.FAILED_GAP_DOWN.value
    NEEDS_PREV_SESSION = True
    start, end = time(9, 35), time(10, 30)

    def setup(self, b, indicators):
        level = self._prev.low
        if (b[0]["open"] < level and b[-2]["close"] <= level < b[-1]["close"]
                and b[-1]["close"] > b[-2]["high"]):
            return 1, extremes(b[-3:])[0]


class LowerHigh(Candidate):
    """Short-side continuation after a lower high and loss of pullback support."""
    name = StrategyName.LOWER_HIGH.value
    target_r = None
    start, end = time(10, 15), time(11, 25)

    def setup(self, b, indicators):
        low, high = extremes(b[:-3])
        support, peak = extremes(b[-3:-1])
        if (peak < (high + low) / 2 and b[-2]["close"] > b[-3]["close"]
                and b[-1]["close"] < support and b[-1]["close"] < b[0]["open"]):
            return -1, peak


class PriorCloseLoss(Candidate):
    """Two closes below the prior close following a positive opening gap."""
    name = StrategyName.PRIOR_CLOSE_LOSS.value
    target_r = None
    NEEDS_PREV_SESSION = True
    start, end = time(9, 35), time(11, 25)

    def setup(self, b, indicators):
        level = self._prev.close
        if b[0]["open"] > level and b[-3]["close"] >= level > b[-2]["close"] > b[-1]["close"]:
            return -1, extremes(b[-4:])[1]
