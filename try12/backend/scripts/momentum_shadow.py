"""Local paper worker. Start separately with python -m scripts.momentum_shadow."""

import asyncio
import json
import logging
import math
import socket
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import date, timezone
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.models.paper_trade import PaperPosition, StrategySignal, TradingMode
from app.db.models.risk import PositionEvent
from app.runtime.context import ctx, now_utc, params, sessions
from app.services.trading import fills
from app.services.trading import paper_engine as pe
from app.services.trading.no_trade import ReasonCode, Stage
from app.services.trading.option_selector import OptionSelector
from scripts import forward_trial as trial
from scripts import shadow_stall, shadow_pullback

BOOK = Path(__file__).resolve().parents[1] / "shadow_data" / "momentum.sqlite3"
MOM = "MOMENTUM_BURST"
EMA = "EMA_RSI_PULLBACK_15M"
DELTA_KEY = "ema_delta_050_v1"
PM = "AFTERNOON_CONTINUATION"
TRAIL_LABEL = "PM_RETRY_2R"
extra_expiry: ContextVar[date | None] = ContextVar("extra_expiry", default=None)


class ShadowSelector(OptionSelector):
    def _strike_steps(self):
        if extra_expiry.get() is not None:
            return (-1, 2, 3)
        return None

    async def select(self, **kw):
        expiry = extra_expiry.get()
        if expiry is not None:
            if kw["strategy_name"] != MOM or kw["underlying"] != "NIFTY":
                raise RuntimeError("Invalid fallback scope")
            kw["expiry"] = expiry
        p = kw["params"]
        kw["params"] = replace(
            p,
            allow_ltp_only_fill=False,
            max_spread_pct=min(p.max_spread_pct, p.quote_max_spread_pct),
        )
        return await super().select(**kw)

    async def _build_candidates(self, *args, **kwargs):
        candidates, rejects, choice = await super()._build_candidates(*args, **kwargs)
        valid = []
        for c in candidates:
            if fills.quote_valid(c.bid, c.ask, c.tick_age_s, kwargs["params"]):
                valid.append(c)
            else:
                key = ReasonCode.QUOTE_UNAVAILABLE.value
                rejects[key] = rejects.get(key, 0) + 1
        return valid, rejects, choice


class TryExtraStrikes(Exception):
    pass


def retry_levels(pos):
    """Premium risk stays anchored to the original fill and stop, even after restart."""
    if (pos.mode != TradingMode.PAPER or pos.strategy_name != PM
            or pos.underlying != "NIFTY"
            or (pos.entry_indicators or {}).get("trial_retry") is not True):
        return None
    entry, initial = pos.actual_entry, pos.initial_stop_loss
    if not (entry and initial and math.isfinite(entry) and 0 < initial < entry):
        return None
    risk = round(entry - initial, 2)
    return (risk, round(entry + 2 * risk, 2)) if risk > 0 else None


def delta_comparison(selected, ranked):
    """Observe selector quotes only. Keep the existing rank as the tie breaker."""
    def snapshot(c):
        return dict(token=c.token, strike=c.strike, delta=c.delta_est,
                    bid=c.bid, ask=c.ask, age_s=c.tick_age_s, ltp=c.ltp)

    eligible = [
        c for c in ranked
        if c.expiry == selected.expiry and c.option_type == selected.option_type
        and c.delta_est is not None and 0 < abs(c.delta_est) <= 1
    ]
    if not eligible:
        return {"state": "unavailable"}
    best = min(eligible, key=lambda c: abs(abs(c.delta_est) - 0.50))
    return dict(state="same" if best.token == selected.token else "different",
                expiry=selected.expiry.isoformat(), side=selected.option_type,
                current=snapshot(selected), alternative=snapshot(best))


class ShadowEngine(trial.TrialEngine):
    async def _save_signal(self, signal, status, selected=None, **kwargs):
        # At this point sizing and the final quote check have already chosen
        # the actual position. Only annotate a copy for the signal ledger.
        if (status == pe.SignalStatus.SELECTED and selected is not None
                and signal.strategy_name == EMA and signal.underlying == "NIFTY"):
            try:
                observation = delta_comparison(selected, kwargs["selection"].ranked)
                json.dumps(observation, allow_nan=False)
                signal = replace(signal, indicators={**(signal.indicators or {}),
                                                      DELTA_KEY: observation})
            except Exception:
                logging.getLogger(__name__).exception("Skipped Shadow EMA delta observation")
        return await super()._save_signal(signal, status, selected=selected, **kwargs)

    async def _check_plan(self, pos, plan, ltp, tick):
        # Normal exits have priority. A closed row cannot be updated below.
        await super()._check_plan(pos, plan, ltp, tick)
        levels = retry_levels(pos)
        if not levels or plan.strategy != PM or not tick:
            return
        risk, trigger = levels
        if not math.isfinite(ltp) or ltp < trigger:
            return
        new_stop = fills.floor_tick(ltp - risk)
        old_stop = max(pos.stop_loss or 0, pos.trailing_sl or 0)
        if new_stop <= old_stop:
            return
        age = fills.tick_age_seconds(tick, now_utc())
        if not fills.quote_valid(tick.get("best_bid"), tick.get("best_ask"), age, params()):
            return
        # Match the recorded-tick replay when advancing the stop. This must
        # never block an existing protective exit, which runs before this hook.
        depth = tick.get("best_bid_qty")
        if not isinstance(depth, (int, float)) or not math.isfinite(depth) or depth < pos.quantity:
            return
        # The stored stop is the high-water mark less 1R. Update it and its
        # audit event atomically, never relaxing a concurrent, tighter stop.
        run_id = ctx().run_id
        async with sessions()() as db:
            advanced = await db.execute(
                update(PaperPosition)
                .where(
                    PaperPosition.id == pos.id,
                    PaperPosition.run_id == run_id,
                    PaperPosition.is_open.is_(True),
                    PaperPosition.stop_loss == pos.stop_loss,
                    func.coalesce(PaperPosition.trailing_sl, 0) < new_stop,
                )
                .values(stop_loss=new_stop, trailing_sl=new_stop)
            )
            if advanced.rowcount != 1:
                return
            db.add(PositionEvent(
                position_id=pos.id, run_id=run_id, event_type="TRAIL_ADVANCE",
                occurred_at=now_utc(), price=float(ltp), from_value=old_stop,
                to_value=new_stop, tier_label=TRAIL_LABEL,
                detail={"risk": risk, "trigger": trigger,
                        "quote": fills.quote_record(tick, age, pos.quantity, "bid")},
            ))
            await db.commit()
        pos.stop_loss = pos.trailing_sl = new_stop

    async def _reject(self, signal, stage, code, reason, **kw):
        if extra_expiry.get() is not None:
            return await pe.PaperEngine._reject(self, signal, stage, code, reason, **kw)
        details = kw.get("context") or {}
        selection = kw.get("selection")
        if (
            signal.strategy_name == MOM
            and signal.underlying == "NIFTY"
            and stage == Stage.SIZING
            and code == ReasonCode.SIZED_TO_ZERO
            and details.get("binding_clamp") == "max_risk_per_trade"
            and selection
            and selection.candidate
            and selection.expiry.expiry
        ):
            # The existing trial's normal-volatility stop retry always has priority.
            retry = trial.retry_signal(
                signal,
                stage,
                code,
                details,
                trial.strategy_orchestrator.current_regime_v2(signal.underlying),
            )
            if retry:
                raise trial.RetrySizing(retry)
            tagged = replace(
                signal,
                indicators={
                    **signal.indicators,
                    "momentum_fallback": True,
                    "fallback_reason": reason,
                    "fallback_expiry": selection.expiry.expiry.isoformat(),
                },
            )
            raise TryExtraStrikes(tagged, selection.expiry.expiry)
        return await super()._reject(signal, stage, code, reason, **kw)

    async def handle_signal(self, signal):
        try:
            return await super().handle_signal(signal)
        except TryExtraStrikes as exc:
            tagged, expiry = exc.args
        token = extra_expiry.set(expiry)
        try:
            return await pe.PaperEngine.handle_signal(self, tagged)
        finally:
            extra_expiry.reset(token)


async def audit(db):
    signals = (
        await db.scalars(
            select(StrategySignal).where(StrategySignal.strategy_name.in_([MOM, EMA]))
        )
    ).all()
    positions = (
        await db.scalars(select(PaperPosition).order_by(PaperPosition.id.desc()))
    ).all()
    attempts = [s for s in signals if s.strategy_name == MOM and (s.indicators or {}).get("momentum_fallback")]
    observations = {
        s.id: s.indicators[DELTA_KEY] for s in signals
        if s.strategy_name == EMA and DELTA_KEY in (s.indicators or {})
    }
    comparisons = [
        dict(position_id=p.id, entry_time=p.entry_time.replace(tzinfo=timezone.utc)
             if p.entry_time.tzinfo is None else p.entry_time, actual_fill=p.actual_entry,
             **observations[p.signal_id])
        for p in positions if p.strategy_name == EMA and p.signal_id in observations
    ]
    extra = [
        p for p in positions if (p.entry_indicators or {}).get("momentum_fallback")
    ]
    return {
        "attempts": len(attempts),
        "ema_delta_comparison": {
            "recorded": len(comparisons),
            "different": sum(r["state"] == "different" for r in comparisons),
            "recent": comparisons[:20],
        },
        "afternoon_retry_trail": {
            "policy": TRAIL_LABEL, "activate_r": 2, "distance_r": 1,
            "open": [
                {"symbol": p.symbol, "risk": levels[0], "trigger": levels[1],
                 "stop": p.trailing_sl or p.stop_loss, "armed": p.trailing_sl is not None}
                for p in positions if p.is_open and (levels := retry_levels(p))
            ],
        },
        "entries": len(extra),
        "closed_net": round(sum(p.net_pnl for p in extra if not p.is_open), 2),
        "last_skip": next(
            (
                s.skip_reason
                for s in sorted(attempts, key=lambda s: s.id, reverse=True)
                if s.skip_reason
            ),
            None,
        ),
        "recent": [
            {
                "symbol": p.symbol,
                "strategy": p.strategy_name,
                "entry": p.entry_fill_source,
                "exit": p.exit_fill_source,
                "net": p.net_pnl if not p.is_open else None,
                "fallback": bool((p.entry_indicators or {}).get("momentum_fallback")),
            }
            for p in positions[:20]
        ],
    }


@asynccontextmanager
async def lifespan(app):
    if __name__ != "__main__":
        raise RuntimeError("Run in an independent interpreter")
    trial.settings.ALERT_TELEGRAM_BOT_TOKEN = None
    BOOK.parent.mkdir(exist_ok=True)
    if BOOK.resolve() != BOOK or (BOOK.exists() and BOOK.stat().st_nlink != 1):
        raise RuntimeError("Expected private shadow database")
    url = "sqlite+aiosqlite:///" + BOOK.as_posix()
    trial.create_sqlite_schema(url)
    engine = create_async_engine(url, connect_args={"timeout": 15})
    factory = async_sessionmaker(engine, expire_on_commit=False)
    rc, since = await trial.prepare(factory)
    await trial.redis_cache.connect()
    with trial.using(rc):
        pe.option_selector = ShadowSelector()
        pe.paper_engine = trial.sr.paper_engine = ShadowEngine()
        # This worker runs in its own process. Scope the factory to startup.
        from unittest.mock import patch
        with patch.object(trial.sr, "build_strategies", shadow_pullback.shadow_strategies):
            await trial.sr.strategy_runner.start()
        burst = trial.sr.strategy_runner.find_strategy("NIFTY", MOM)
        if not isinstance(burst, shadow_pullback.ShallowPullback):
            raise RuntimeError("Shadow pullback strategy missing")
        app.state.burst = burst
        app.state.status = {"state": "Starting"}
        app.state.factory = factory
        app.state.costs = {
            k: getattr(rc.params.current(), k)
            for k in (
                "brokerage_per_lot_per_leg",
                "stt_sell_pct",
                "exchange_txn_pct",
                "sebi_per_crore",
                "stamp_buy_pct",
                "gst_pct",
                "quote_slippage_pct",
            )
        }
        task = asyncio.create_task(trial.refresh(app, rc, since))
        app.state.stall = None
        observer = asyncio.create_task(shadow_stall.monitor(
            app.state, rc, BOOK.with_name("regular_pm_stall.json")
        ))
        try:
            yield
        finally:
            task.cancel()
            observer.cancel()
            await asyncio.gather(task, observer, return_exceptions=True)
            await trial.sr.strategy_runner.stop()
            await trial.redis_cache.disconnect()
            await engine.dispose()


app = FastAPI(title="TradeMatrix | Momentum shadow", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/status")
async def status():
    data = app.state.status.copy()
    shadow = data.pop("trial", None)
    async with app.state.factory() as db:
        return dict(
            **data,
            account="momentum-shadow",
            shallow_pullback=dict(enabled=True, threshold=shadow_pullback.THRESHOLD,
                                  minutes=shadow_pullback.LIMIT,
                                  pending=app.state.burst.pending is not None),
            capital=80000,
            shadow=shadow,
            costs=app.state.costs,
            momentum=await audit(db),
            afternoon_comparison=getattr(app.state, "stall", None),
        )


@app.get("/")
async def dashboard():
    return FileResponse(Path(__file__).with_suffix(".html"))


if __name__ == "__main__":
    with socket.socket() as sock:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", 8022))
        uvicorn.Server(uvicorn.Config(app, access_log=False)).run(sockets=[sock])
