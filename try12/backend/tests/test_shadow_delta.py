"""Synthetic ticks, fake Redis and isolated SQLite only."""
from datetime import date, time, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.strategies.base import Direction
from scripts import momentum_shadow as shadow
from tests.helpers import (
    allow_regime, make_signal, option_row, pin_ist_time, run, seed_config,
    with_cfg, with_instruments, with_params,
)


def test_scope_ties_and_invalid_delta():
    def candidate(token, delta, side="PE", day=7):
        return SimpleNamespace(token=token, strike=22600, delta_est=delta,
                               expiry=date(2026, 1, day), option_type=side,
                               bid=99, ask=100, tick_age_s=1, ltp=99.5)

    actual = candidate("actual", -.375)
    other = candidate("first", -.625)
    invalid = [candidate("wrong", .5, "CE"), candidate("later", -.5, day=8),
               candidate("missing", None), candidate("bad", float("nan"))]
    ranked = [*invalid, other, actual]
    before = ranked.copy()
    result = shadow.delta_comparison(actual, ranked)
    assert ranked == before
    assert result["current"]["token"] == "actual"
    assert result["alternative"]["token"] == "first"
    assert shadow.delta_comparison(actual, invalid)["state"] == "unavailable"
    assert shadow.delta_comparison(actual, [actual])["state"] == "same"


@pytest.mark.parametrize("side", ["CE", "PE"])
@pytest.mark.parametrize("case", ["observe", "control", "broken", "stale", "other"])
def test_entry(runtime_ctx, sqlite_db, monkeypatch, fake_redis, side, case):
    run(seed_config(sqlite_db))
    pin_ist_time(monkeypatch, time(10))
    strategy = shadow.MOM if case == "other" else shadow.EMA
    allow_regime(monkeypatch, user_flags={strategy: True})
    monkeypatch.setattr(shadow.pe, "option_selector", shadow.ShadowSelector())
    expiry = runtime_ctx.clock.trading_day() + timedelta(days=7)
    sign = 1 if side == "CE" else -1
    rows = [option_row(22600 + sign*i*50, expiry, kind=side) for i in (0, 1)]
    for i, (row, price) in enumerate(zip(rows, (100, 80), strict=True)):
        fake_redis.put_tick(row.token, price, bid=price-.1, ask=price+.1,
                            oi=300000, volume=20000, age_s=1000 if case == "stale" and not i else 1)
    rc = with_cfg(runtime_ctx, capital=80000, max_lots_per_trade=1)
    rc = with_params(rc, forward_trio=True, max_risk_per_trade_pct=2,
                     fixed_fraction_pct=40, partial_exit_enabled=False)
    engine = shadow.trial.TrialEngine() if case == "control" else shadow.ShadowEngine()
    if case == "broken":
        monkeypatch.setattr(shadow, "delta_comparison", lambda *a: {"bad": float("nan")})
    signal = make_signal(strategy=strategy, sl_pct=.2, target_pct=.4,
                         direction=Direction.BUY if sign == 1 else Direction.SELL)

    async def trade():
        assert await engine.handle_signal(signal)
        async with sqlite_db() as db:
            pos = (await db.scalars(select(shadow.PaperPosition))).one()
            saved = (await db.scalars(select(shadow.StrategySignal))).one()
            report = (await shadow.audit(db))["ema_delta_comparison"]
        assert shadow.DELTA_KEY not in signal.indicators
        assert report["nifty_positions"] == int(case != "other")
        assert report["unrecorded"] == int(case in ("control", "broken"))
        assert report["unavailable"] == 0
        assert shadow.DELTA_KEY not in pos.entry_indicators
        assert pos.signal_id == saved.id and pos.strike == saved.suggested_strike
        if case != "other":
            assert pos.strike == 22600 + sign*50
            assert pos.quantity == 65 and pos.entry_fill_source == "ASK"
            assert pos.actual_entry == 80.15
            assert (pos.initial_stop_loss, pos.stop_loss, pos.target) == (64.1, 64.1, 112.25)
            assert pos.brokerage == 20
        if case in ("observe", "stale"):
            record = saved.indicators[shadow.DELTA_KEY]
            assert record["current"]["strike"] == pos.strike
            assert record["alternative"]["strike"] == (pos.strike if case == "stale" else 22600)
            assert report["recorded"] == 1 and report["different"] == int(case == "observe")
            assert report["recent"][0]["actual_fill"] == pos.actual_entry
        else:
            assert report["recorded"] == 0 and shadow.DELTA_KEY not in saved.indicators
        if case != "other":
            await engine._close_position(pos.id, 120, "TARGET")
            async with sqlite_db() as db:
                closed = (await db.scalars(select(shadow.PaperPosition))).one()
                assert closed.brokerage == 40 and closed.statutory_charges > 0
                assert closed.net_pnl == round(closed.gross_pnl - 40 - closed.statutory_charges, 2)
                assert (await shadow.audit(db))["ema_delta_comparison"] == report

    with shadow.trial.using(with_instruments(rc, rows)):
        run(trade())
