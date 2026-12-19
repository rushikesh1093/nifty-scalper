from datetime import datetime, time, timedelta
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.core.paper_budget import budget_params
from app.research.data import IST
from app.runtime.live import params_from_row
from app.services.trading.exit_plan import SESSION_EXIT, ExitPlan, tick_action
from app.strategies.pair_confirmation import aligned_pullback, midday_burst


def bars(hour, minute, n=100):
    at = datetime(2026, 12, 14, hour, minute, tzinfo=IST)
    return [
        {
            "timestamp": (at - timedelta(minutes=n - i)).isoformat(),
            "open": 100 + i,
            "low": 99 + i,
            "high": 101 + i,
            "close": 101 + i,
            "volume": 5,
        }
        for i in range(n)
    ]


def test_profile_is_paper_only(monkeypatch):
    for key in (
        "PAPER_MOMENTUM_2R",
        "PAPER_EMA_RSI_MORNING_ONLY",
        "PAPER_PAIR_CONFIRMATION",
    ):
        monkeypatch.setattr(settings, key, True)
    assert params_from_row(SimpleNamespace(mode="PAPER")).pair_confirmation
    assert not params_from_row(SimpleNamespace(mode="LIVE")).pair_confirmation
    assert not budget_params(80000).pair_confirmation
    assert not budget_params(80000, pair_confirmation=True).validate()


@pytest.mark.parametrize("side,sign", [("BUY", 1), ("SELL", -1)])
def test_burst_limits(side, sign):
    p = ExitPlan(
        "MOMENTUM_BURST",
        side,
        200,
        200 - 25 * sign,
        200 + 50 * sign,
        min_spot_risk=20,
        target_r=2,
    )
    assert not midday_burst(p, bars(12, 10))
    assert not midday_burst(p, bars(13, 35))
    assert not midday_burst(p, bars(12, 15)[:-3] + bars(12, 15)[-2:])
    plan = midday_burst(p, bars(12, 15))
    assert plan.at_fill(200 - 6 * sign) is None
    filled = plan.at_fill(200 + sign)
    assert filled.spot_target == 200 + 66 * sign
    assert tick_action(filled, 200, None, time(13, 45)) == SESSION_EXIT
    assert p.target_r == 2


def test_ema_tightens_and_rejects_opposing_closes():
    history = bars(11, 0)
    plan = ExitPlan("EMA_RSI_PULLBACK_15M", "BUY", 200, 100)
    accepted = aligned_pullback(plan, history, history)
    assert accepted and plan.spot_stop < accepted.spot_stop < plan.spot_entry
    assert accepted.spot_target is None and accepted.exit_at is None
    assert not aligned_pullback(
        ExitPlan(plan.strategy, "SELL", 200, 220), history, history
    )
    assert not aligned_pullback(plan, history, history[:-1])
    history[-1].update(close=194, low=193)
    plan.spot_entry = 194
    assert not aligned_pullback(plan, history, history)


def test_trio_afternoon_filter(monkeypatch):
    from app.services.trading import regime_v2
    regime = SimpleNamespace(vol="NORMAL")
    monkeypatch.setattr(regime_v2, "classify_v2", lambda *args: regime)
    plan = ExitPlan("EMA_RSI_PULLBACK_15M", "BUY", 200, 100)
    def check(h, m):
        history = bars(h, m)
        return aligned_pullback(plan, history, history, forward_trio=True)
    assert not check(12, 0)
    assert check(12, 15).spot_stop == 193
    assert check(14, 15)
    assert not check(14, 30)
    regime.vol = "HIGH"
    assert not check(12, 15)
