from datetime import datetime, time, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from scripts.forward_trial import (
    Market,
    PaperPosition,
    TrialEngine,
    pe,
    strategy_orchestrator,
    summary,
    using,
)
from tests.helpers import (
    allow_regime,
    fake_candidate,
    make_signal,
    pin_ist_time,
    run,
    seed_config,
    stub_select,
    with_cfg,
    with_params,
)


def test_private_cache():
    async def check():
        market = Market(object())
        await market.set("pos:1", {"price": 15})
        assert await market.get("pos:1") == {"price": 15}
        await market.delete("pos:1")
        assert await market.get("pos:1") is None
        await market.publish_signal("test", {})
        assert await market.get_daily_candles("test", None) is None

    run(check())


@pytest.mark.parametrize(
    "strategy,price,vol,opened,retry",
    [
        ("MOMENTUM_BURST", 130, "NORMAL", True, True),
        ("AFTERNOON_CONTINUATION", 95, "NORMAL", True, True),
        ("MOMENTUM_BURST", 130, "HIGH", False, False),
        ("EMA_RSI_PULLBACK_15M", 130, "NORMAL", False, False),
        ("MOMENTUM_BURST", 80, "NORMAL", True, False),
        ("MOMENTUM_BURST", 190, "NORMAL", False, False),
    ],
)
def test_book(runtime_ctx, sqlite_db, monkeypatch, strategy, price, vol, opened, retry):
    run(seed_config(sqlite_db))
    pin_ist_time(monkeypatch, time(10))
    allow_regime(monkeypatch, user_flags={strategy: True})
    monkeypatch.setattr(
        strategy_orchestrator,
        "current_regime_v2",
        lambda u: SimpleNamespace(data_ok=True, vol=vol),
    )
    candidate = fake_candidate(ltp=price, bid=price - .1, ask=price + .1, tick_age_s=1)
    runtime_ctx.market.put_tick(candidate.token, price, bid=candidate.bid, ask=candidate.ask, age_s=1)
    candidate.source_tick = dict(runtime_ctx.market.kv["tick:" + candidate.token])
    stub_select(monkeypatch, candidate)
    signal = make_signal(strategy=strategy, sl_pct=0.2, target_pct=0.4)
    rc = with_cfg(runtime_ctx, capital=80000, max_lots_per_trade=1)
    rc = with_params(
        rc,
        forward_trio=True,
        max_risk_per_trade_pct=2,
        fixed_fraction_pct=40,
        partial_exit_enabled=False,
    )
    engine = TrialEngine()

    async def trade():
        if retry:
            assert not await pe.paper_engine.handle_signal(signal)
        assert await engine.handle_signal(signal) == opened
        assert signal.sl_pct == 0.2 and "trial_retry" not in signal.indicators
        async with sqlite_db() as db:
            position = (await db.scalars(select(PaperPosition))).one_or_none()
        assert bool(position) == opened
        if opened:
            assert bool(position.entry_indicators.get("trial_retry")) == retry
            await engine._close_position(position.id, price + 10, "TARGET")
            async with sqlite_db() as db:
                result = await summary(db, datetime(2000, 1, 1, tzinfo=timezone.utc))
            assert result["closed"] == result["entries"] == 1
            assert result["charges"] > 0 and result["brokerage"] == 40
            assert result["net"] == round(result["gross"] - 40 - result["charges"], 2)

    with using(rc):
        run(trade())
