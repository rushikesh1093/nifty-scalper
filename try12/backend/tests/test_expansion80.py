from datetime import datetime
from types import SimpleNamespace

import pytest

from app.core.paper_budget import budget_params
from app.research.expansion80 import EMA, MOM, cheaper_first, select, stats
from app.research.expansion_hold import candidates
from app.services.trading.exit_plan import ExitPlan
from app.strategies.pair_confirmation import aligned_pullback


def event(name, at, side="BUY"):
    plan = ExitPlan(name, side, 22500, 22450 if side == "BUY" else 22550)
    return {
        "at": "2026-07-14T" + at + ":00+05:30",
        "name": name,
        "spot": 22500,
        "opening": 22501,
        "signal": plan.to_dict(),
        "minutes": 15 if name == EMA else 5,
        "low5": 22477,
        "high5": 22528,
        "vol": "NORMAL",
    }


@pytest.mark.parametrize("side,expected", [("BUY", 22476), ("SELL", 22529)])
def test_ema_stop_is_set_before_next_open(side, expected):
    e = event(EMA, "12:45", side)
    assert not select([e])
    assert select([e], afternoon=True, stop=5)[0]["plan"]["spot_stop"] == expected
    e["opening"] = expected
    assert not select([e], afternoon=True, stop=5)


def test_momentum_target_anchored_to_open():
    config = candidates()["ema1_90"]
    events = [event(MOM, "10:30"), event(MOM, "12:30")]
    (t,) = select(events, target=config["target"], hold=config["hold"])
    assert t["plan"]["spot_target"] == 22501 + 3.5 * 51


def test_only_prefer_cheaper_for_ema_reserve_second_strike():
    def rank(e, at, expiry, iv, width, p, fraction, qty):
        assert p.max_otm_strikes == 2
        return [SimpleNamespace(strike=k, ltp=22650 - k) for k in (22600, 22500, 22550)]

    profile = budget_params(80000)
    picker = cheaper_first(rank, 1, (EMA,), True)
    for name, expected in [(EMA, [22550, 22500, 22600]), (MOM, [22500, 22550, 22600])]:
        assert [
            c.strike
            for c in picker(
                event(name, "12:30"), None, None, None, None, profile, None, 65
            )
        ] == expected
    assert profile.max_otm_strikes == 1


def test_paper_confirmation_still_morning_only():
    from datetime import timedelta

    at = datetime.fromisoformat("2026-07-14T12:45:00+05:30")
    today = [{"timestamp": at - timedelta(minutes=i)} for i in range(15, 0, -1)]
    assert aligned_pullback(None, today, []) is None


def test_drawdown_includes_first_loss_and_intraday_peak():
    rows = [
        {
            "trading_day": "2026-07-14",
            "net": x,
            "gross": x,
            "statutory": 0,
            "brokerage": 0,
            "spread_slippage": 0,
        }
        for x in (-20, 55, -30)
    ]
    assert stats(rows)["net"] == 5
    assert stats(rows)["drawdown"] == -30
