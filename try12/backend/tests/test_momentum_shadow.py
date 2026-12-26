from datetime import time, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.strategies.base import Direction
from scripts.momentum_shadow import (
    MOM,
    PaperPosition,
    ShadowEngine,
    ShadowSelector,
    audit,
    extra_expiry,
    pe,
    trial,
)
from tests.helpers import (
    allow_regime,
    make_signal,
    option_row,
    pin_ist_time,
    run,
    seed_config,
    with_cfg,
    with_instruments,
    with_params,
)


@pytest.mark.parametrize(
    "strategy,step,price,age,expected",
    [
        (MOM, 2, 190, 1, 2),
        (MOM, 3, 190, 1, 3),
        (MOM, -1, 190, 1, -1),
        (MOM, 2, 80, 1, 0),
        (MOM, 2, 130, 1, 0),
        (MOM, 2, 190, 1000, None),
        (MOM, 2, None, 1, None),
        (MOM, 2, 190, None, None),
        ("EMA_RSI_PULLBACK_15M", 3, 190, 1, None),
        ("AFTERNOON_CONTINUATION", 2, 190, 1, None),
    ],
)
@pytest.mark.parametrize("side", ["CE", "PE"])
def test_shadow(
    runtime_ctx,
    sqlite_db,
    monkeypatch,
    fake_redis,
    strategy,
    step,
    price,
    age,
    expected,
    side,
):
    run(seed_config(sqlite_db))
    pin_ist_time(monkeypatch, time(10))
    allow_regime(monkeypatch, user_flags={strategy: True})
    monkeypatch.setattr(
        trial.strategy_orchestrator,
        "current_regime_v2",
        lambda u: SimpleNamespace(data_ok=True, vol="NORMAL"),
    )
    monkeypatch.setattr(pe, "option_selector", ShadowSelector())
    expiry = runtime_ctx.clock.trading_day() + timedelta(days=7)
    sign = 1 if side == "CE" else -1
    rows = [option_row(22600 + sign * i * 50, expiry, kind=side) for i in (0, step)]
    for row, ltp in zip(rows, (price, 80), strict=True):
        if ltp:
            valid = age is not None or row is rows[0]
            fake_redis.put_tick(
                row.token,
                ltp,
                bid=ltp - 0.1 if valid else 0,
                ask=ltp + 0.1 if valid else 0,
                oi=300000,
                volume=20000,
                age_s=(age or 0) if row is rows[1] else 1,
            )
    rc = with_cfg(runtime_ctx, capital=80000, max_lots_per_trade=1)
    rc = with_params(
        rc,
        forward_trio=True,
        max_risk_per_trade_pct=2,
        fixed_fraction_pct=40,
        partial_exit_enabled=False,
    )
    engine = ShadowEngine()
    signal = make_signal(
        strategy=strategy,
        sl_pct=0.2,
        target_pct=0.4,
        direction=Direction.BUY if sign == 1 else Direction.SELL,
    )

    async def trade():
        assert await engine.handle_signal(signal) == (expected is not None)
        assert (
            extra_expiry.get() is None and "momentum_fallback" not in signal.indicators
        )
        async with sqlite_db() as db:
            pos = (await db.scalars(select(PaperPosition))).one_or_none()
            report = await audit(db)
        assert report["attempts"] == int(strategy == MOM and price == 190)
        if expected is None:
            assert pos is None
            return
        assert pos.strike == 22600 + sign * expected * 50 and pos.expiry == expiry
        assert pos.entry_fill_source == "ASK"
        assert bool(pos.entry_indicators.get("trial_retry")) == (price != 80)
        assert bool(pos.entry_indicators.get("momentum_fallback")) == bool(expected)
        await engine._close_position(pos.id, 120, "TARGET")
        async with sqlite_db() as db:
            closed = await db.get(PaperPosition, pos.id)
            assert closed.brokerage == 40 and closed.statutory_charges > 0
            assert closed.net_pnl == round(
                closed.gross_pnl - 40 - closed.statutory_charges, 2
            )
            assert (await audit(db))["closed_net"] == (
                closed.net_pnl if expected else 0
            )

    with trial.using(with_instruments(rc, rows)):
        run(trade())
