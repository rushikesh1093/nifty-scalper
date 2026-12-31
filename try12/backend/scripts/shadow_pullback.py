"""Momentum entry confirmation for the separate Shadow paper worker."""
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from math import isfinite

from app.services.market_data.timestamps import try_normalize_candle_timestamp
from app.services.trading.exit_plan import ExitPlan
from app.strategies.base import SignalEvent
from app.strategies.indicators import atr
from app.strategies.strategies import MomentumBurstStrategy, build_strategies

MINUTE = timedelta(minutes=1)
LIMIT = 5
THRESHOLD = 3.0
CUTOFF = time(13, 30)


@dataclass
class Pending:
    signal: SignalEvent
    start: datetime
    midpoint: float
    ratio: float
    elapsed: int = 0
    touched: bool = False


class ShallowPullback(MomentumBurstStrategy):
    """Wait for a midpoint touch and recovery only after a stretched burst."""

    def __init__(self, underlying="NIFTY"):
        super().__init__(underlying)
        self.pending = None

    async def evaluate(self, candles, indicators):
        if self.pending:
            confirmed = self._advance(candles[-1], indicators)
            if confirmed or self.pending:
                return confirmed

        signal = await super().evaluate(candles, indicators)
        if not signal:
            return None
        bars = self._bars(candles)
        last = bars[-1]
        if last["end"] - bars[-4]["end"] != 15 * MINUTE:
            return None
        volatility = float(atr(*[[b[k] for b in bars] for k in ("high", "low", "close")], 14)[-1])
        if not isfinite(volatility) or volatility <= 0:
            return None
        plan = ExitPlan.from_dict(signal.exit_plan)
        ratio = plan.sign * (last["close"] - bars[-4]["close"]) / volatility
        if ratio < THRESHOLD:
            return signal
        if last["end"].time() < CUTOFF:
            self.pending = Pending(signal, last["end"], (last["high"] + last["low"]) / 2, ratio)
        return None

    def _advance(self, candle, indicators):
        wait = self.pending
        stamp = try_normalize_candle_timestamp(candle.get("timestamp"))
        expected = wait.start + wait.elapsed * MINUTE
        if stamp and stamp < expected:
            return None  # repeated observation of an already processed minute
        if (stamp != expected or self.open_positions or
                (stamp + MINUTE).time() > CUTOFF):
            self.pending = None
            return None

        signal = wait.signal
        plan = ExitPlan.from_dict(signal.exit_plan)
        extreme = candle["low" if plan.sign > 0 else "high"]
        close = candle["close"]
        if (not isfinite(extreme) or not isfinite(close)
                or plan.sign * (extreme - plan.spot_stop) <= 0):
            self.pending = None
            return None
        wait.elapsed += 1
        wait.touched |= plan.sign * (extreme - wait.midpoint) <= 0
        if wait.touched and plan.sign * (close - signal.spot_price) > 0:
            self.pending = None
            # The paper engine reanchors this plan to the actual spot at fill.
            plan.spot_entry = close
            plan.spot_target = round(close + plan.target_r * (close - plan.spot_stop), 2)
            plan.exit_at = (stamp + MINUTE + timedelta(minutes=90)).strftime("%H:%M")
            evidence = dict(trigger=wait.start.isoformat(), midpoint=wait.midpoint,
                            ratio=wait.ratio, delay_minutes=wait.elapsed)
            return self._plan_signal(signal.direction, close,
                                     {**indicators, "shadow_pullback": evidence},
                                     f"Shallow pullback after {wait.elapsed} min", plan)
        if wait.elapsed >= LIMIT or (stamp + MINUTE).time() == CUTOFF:
            self.pending = None
        return None


def shadow_strategies(underlying):
    return [ShallowPullback(underlying) if underlying == "NIFTY" and type(s) is MomentumBurstStrategy
            else s for s in build_strategies(underlying)]
