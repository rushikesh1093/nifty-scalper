"""Synthetic closed-minute tests. No broker, ledger or live Redis needed."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from app.core.paper_budget import budget_params
from app.research.sim import research_context
from app.runtime.context import using
from app.services.replay.ports_impl import ReplayClock
from app.strategies.strategies import MomentumBurstStrategy, build_strategies
from scripts.shadow_pullback import ShallowPullback, shadow_strategies


def test_shadow_scope():
    for name in ("BANKNIFTY", "NIFTY"):
        baseline = build_strategies(name)
        shadow = shadow_strategies(name)
        assert [s.name for s in baseline] == [s.name for s in shadow]
        for a, b in zip(baseline, shadow):
            if a.name == "MOMENTUM_BURST" and name == "NIFTY":
                assert type(a) is MomentumBurstStrategy and type(b) is ShallowPullback
            else:
                assert type(a) is type(b)


@pytest.mark.parametrize("side", [1, -1])
@pytest.mark.parametrize("case", ["recover", "ordinary", "stop", "gap", "timeout", "cutoff", "fifth"])
def test_confirmation(side, case):
    at = datetime.fromisoformat("2026-12-31T13:10:00+05:30")
    if case == "cutoff":
        at = at.replace(minute=30)
    minute = timedelta(minutes=1)
    clock = ReplayClock(at)
    params = replace(budget_params(80000, pair_confirmation=True), forward_trio=True)

    def candle(t, o, h, l, c):
        def px(n):
            return 25000 + side * n
        return dict(timestamp=t, open=px(o), high=max(px(h), px(l)),
                    low=min(px(h), px(l)), close=px(c))

    async def exercise():
        bars = [(0, 9, -9, 0)] * 30
        if case == "ordinary":
            bars += [(0, 14, -3, 12), (12, 25, 8, 24), (24, 38, 21, 36)]
        else:
            bars += [(0, 32, -2, 30), (30, 81, 29, 80), (80, 120, 80, 115)]
        rows = [candle(at - (len(bars)*5-i*5-j)*minute, *bar)
                for i, bar in enumerate(bars) for j in range(5)]
        strat = ShallowPullback()
        strat.history = rows
        original = await MomentumBurstStrategy().evaluate(rows, {})
        assert original
        first = await strat.evaluate(rows, {})
        if case == "ordinary":
            assert first == original
            return
        assert first is None
        if case == "cutoff":
            assert strat.pending is None
            return
        assert strat.pending.midpoint == 25000 + side*100
        for i in range(6):
            t = at + i*minute
            if case == "gap" and i == 0:
                continue
            low = 80 if case == "stop" else 100
            close = 117 if i >= {"timeout": 5, "fifth": 4}.get(case, 1) else 112
            rows.append(candle(t, 112, 119, low, close))
            clock.set(t + minute)
            sig = await strat.evaluate(rows, {"minute": i})
            if (case, i) in (("recover", 1), ("fifth", 4)):
                assert sig.signal_time == clock.now_utc()
                assert sig.indicators["shadow_pullback"]["delay_minutes"] == i+1
                assert sig.indicators["minute"] == i
                assert sig.spot_price == 25000 + side*117
                for key in ("spot_stop", "min_spot_risk", "target_r"):
                    assert sig.exit_plan[key] == original.exit_plan[key]
                assert sig.exit_plan["exit_at"] == (t + 91*minute).strftime("%H:%M")
            else:
                assert sig is None
            assert await strat.evaluate(rows, {}) is None
        assert not strat.pending

    with using(research_context(clock, params)):
        asyncio.run(exercise())
