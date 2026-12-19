"""Single-lot NIFTY paper profile shared by the operator setup and historical audit."""
from app.core.trading_params import TradingParams

STRATEGIES = ("EMA_RSI_PULLBACK_15M", "MOMENTUM_BURST")
RISK_PCT = 2.0


def budget_columns(capital: int) -> dict:
    if capital not in (30000, 35000, 40000, 80000):
        raise ValueError("Expected a paper study budget of 30000, 35000, 40000 or 80000")
    return dict(capital=capital, max_lots_per_trade=1, max_open_positions=1,
                max_trades_per_day=2, max_daily_loss=capital * .03, max_daily_loss_pct=3.,
                fixed_fraction_pct=40., open_exposure_cap_pct=40., trade_amount=None,
                min_rr=2., losing_streak_halt_n=2, strategy_streak_halt_n=2,
                post_loss_cooldown_minutes=15)


def budget_params(capital: int, *, pair_confirmation: bool = False) -> TradingParams:
    return TradingParams(**budget_columns(capital), max_risk_per_trade_pct=RISK_PCT,
                         partial_exit_enabled=False, momentum_2r=True, ema_rsi_morning_only=True,
                         pair_confirmation=pair_confirmation)
