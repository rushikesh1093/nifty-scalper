"""
Canonical strategy names — the single source of truth (design §6.1).

Every consumer (strategy classes, the orchestrator's flag universe, the regime
map, seed scripts, diagnostics and the trading API) imports from here, so a
name that is not a member of ``StrategyName`` cannot be enabled, gated or
reported.

Original eight strategies retained for historical replays:
  VWAP_EMA_PULLBACK      3-min trend pullback to EMA 9/21 above/below VWAP
  ORB_BREAKOUT           5-min close beyond the 09:15-09:30 opening range
  SUPERTREND_EMA         1-min Supertrend flip + EMA 5/13 cross, ADX filter
  FIRST_CANDLE_BREAKOUT  5-min close beyond the 09:15 candle +/- 10 pts
  EMA_RSI_PULLBACK_15M   15-min EMA 9/21 trend, RSI 40-50 / 50-60 pullback
  PIVOT_BOUNCE           3-min bounce / rejection at the daily PP, R1, S1
  MOMENTUM_BURST         5-min three-candle burst beyond EMA 20, ATR > 15
  CPR_VWAP               5-min close beyond a narrow previous-day CPR and VWAP
"""
from enum import Enum


class StrategyName(str, Enum):
    VWAP_EMA_PULLBACK = "VWAP_EMA_PULLBACK"
    ORB_BREAKOUT = "ORB_BREAKOUT"
    SUPERTREND_EMA = "SUPERTREND_EMA"
    FIRST_CANDLE_BREAKOUT = "FIRST_CANDLE_BREAKOUT"
    EMA_RSI_PULLBACK_15M = "EMA_RSI_PULLBACK_15M"
    PIVOT_BOUNCE = "PIVOT_BOUNCE"
    MOMENTUM_BURST = "MOMENTUM_BURST"
    CPR_VWAP = "CPR_VWAP"
    FAILED_GAP_DOWN = "FAILED_GAP_DOWN"
    AFTERNOON_CONTINUATION = "AFTERNOON_CONTINUATION"
    LOWER_HIGH = "LOWER_HIGH"
    PRIOR_CLOSE_LOSS = "PRIOR_CLOSE_LOSS"


ALL_STRATEGY_NAMES: tuple[str, ...] = tuple(s.value for s in StrategyName)

# Stored flags and historical reports use immutable strategy identifiers.
# Never transfer a retired strategy's permission to a different rule.
PAPER_REPLACEMENTS = {
    StrategyName.SUPERTREND_EMA.value: StrategyName.FAILED_GAP_DOWN.value,
    StrategyName.ORB_BREAKOUT.value: StrategyName.AFTERNOON_CONTINUATION.value,
    StrategyName.VWAP_EMA_PULLBACK.value: StrategyName.LOWER_HIGH.value,
    StrategyName.PIVOT_BOUNCE.value: StrategyName.PRIOR_CLOSE_LOSS.value,
}
EXPERIMENTS = frozenset(PAPER_REPLACEMENTS.values())
ORIGINAL_NAMES = tuple(n for n in ALL_STRATEGY_NAMES if n not in EXPERIMENTS)
PAPER_NAMES = tuple(PAPER_REPLACEMENTS.get(n, n) for n in ORIGINAL_NAMES)


def paper_flags(saved: dict | None) -> dict[str, bool]:
    saved = saved or {}
    return {name: saved.get(name, name not in EXPERIMENTS) is True for name in PAPER_NAMES}


def paper_runtime_flags(saved: dict | None) -> dict[str, bool]:
    # A snapshot can also be replayed. Replays treat omitted original names as
    # enabled, so record the retired rules as explicitly disabled.
    return {**dict.fromkeys(PAPER_REPLACEMENTS, False), **paper_flags(saved)}
