"""Regression tests for offline small-account simulations."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.core.paper_budget import budget_params
from app.research.data import IST
from app.research.quant_entries import delayed, make_plan
from app.research.quant_excursions import held, period
from app.research.quant_review import fit, recorded_walk, replay, select
from app.services.trading.exit_plan import ExitPlan

AT = datetime(2026, 1, 5, 10, 0, tzinfo=IST)


def test_historical_boundaries():
    assert [
        period(d) for d in ("2025-10-22", "2025-10-23", "2026-12-11", "2026-12-14")
    ] == ["train", "retest", "retest", "forward"]


@pytest.mark.parametrize("sign,stop,target", [(1, 90, 130), (-1, 110, 70)])
def test_no_exit_bar_overshoot(sign, stop, target):
    bars = [{"open": 100, "low": 60, "high": 140, "close": 120}]
    trade = SimpleNamespace(
        entry_idx=0,
        exit_idx=0,
        sign=sign,
        side="BUY" if sign > 0 else "SELL",
        entry=100,
        exit_px=stop,
        exit_reason="SPOT_SL",
    )
    assert held(bars, trade) == (0, -10)
    trade.exit_px, trade.exit_reason = target, "TARGET"
    bars[0]["low" if sign > 0 else "high"] = 100 - 2 * sign
    assert held(bars, trade) == (30, -2)


def test_structural_stop_and_gap():
    plan = make_plan("Test", 1, 91, 100, 101, AT)
    assert (
        plan.spot_stop == 90.5 and plan.spot_target == 132.5 and plan.exit_at == "10:45"
    )
    assert not make_plan("Test", 1, 91, 100, 105, AT)
    assert not make_plan("Test", 1, 91, 100, 95, AT)
    assert not make_plan("Test", -1, 117, 100, 100, AT)


def test_retest_only_after_confirmed_reversal():
    parent = ExitPlan("MOMENTUM_BURST", "BUY", 100, 80, 140)
    sig = {"idx": 0, "at": AT.isoformat(), "plan": parent.to_dict()}
    bars = [
        {"timestamp": AT, "open": 100, "close": 96, "low": 94, "high": 101},
        {
            "timestamp": AT + timedelta(minutes=1),
            "open": 96,
            "close": 102,
            "low": 95,
            "high": 103,
        },
        {"timestamp": AT + timedelta(minutes=2), "open": 102},
    ]
    session = SimpleNamespace(candles=bars)
    assert next(delayed(sig, session, []))["idx"] == 2
    bars[0]["low"] = 79
    assert not list(delayed(sig, session, []))


def test_no_retest_leakage_and_cash_option():
    rows = [
        {
            "strategy": "Test",
            "step": 0,
            "trading_day": str(i),
            "mode": "base",
            "period": "train",
            "net": 10,
            "cost_est": 100,
        }
        for i in range(40)
    ]
    stats = fit([(None, None, rows + [dict(rows[0], period="retest", net=999999)])])
    assert stats["Test-0"]["mean_net"] == 10
    assert select([dict(rows[0], cost_est=111)], stats) is None
    assert select([dict(rows[0], net=-1000)], stats)["expected"] == 10
    assert select(rows, fit([(None, None, rows[:39])])) is None


def test_missing_quotes_uncertain():
    plan = make_plan("Test", 1, 91, 100, 101, AT)
    e = {"at": AT, "idx": 0, "plan": plan.to_dict()}
    session = SimpleNamespace(candles=[{"timestamp": AT}])
    assert (
        recorded_walk(
            e, session, SimpleNamespace(token="1"), 10, {}, budget_params(30000)
        )
        is None
    )


def test_book_protects_exposure_and_remaining_daily_budget():
    def event(minute):
        at = AT + timedelta(minutes=minute)
        trade = {
            "buy": 120,
            "planned": 500,
            "net": -500,
            "end": at + timedelta(minutes=3),
            "r_net": -1,
        }
        return {"at": at, "name": "Test"}, "ELIGIBLE", [trade]

    trades, log = replay(
        [event(i) for i in (0, 1, 6, 21)], budget_params(30000), "diagnostic", {}
    )
    assert len(trades) == 1
    assert [r["result"] for r in log] == [
        "EXECUTED",
        "OPEN",
        "COOLDOWN",
        "DAILY_OR_KELLY",
    ]
