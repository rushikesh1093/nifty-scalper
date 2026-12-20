"""Local paper worker. Start separately with python -m scripts.momentum_shadow."""

import asyncio
import socket
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import date
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.models.paper_trade import PaperPosition, StrategySignal
from app.services.trading import fills
from app.services.trading import paper_engine as pe
from app.services.trading.no_trade import ReasonCode, Stage
from app.services.trading.option_selector import OptionSelector
from scripts import forward_trial as trial

BOOK = Path(__file__).resolve().parents[1] / "shadow_data" / "momentum.sqlite3"
MOM = "MOMENTUM_BURST"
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


class ShadowEngine(trial.TrialEngine):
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
            select(StrategySignal).where(StrategySignal.strategy_name == MOM)
        )
    ).all()
    positions = (
        await db.scalars(select(PaperPosition).order_by(PaperPosition.id.desc()))
    ).all()
    attempts = [s for s in signals if (s.indicators or {}).get("momentum_fallback")]
    extra = [
        p for p in positions if (p.entry_indicators or {}).get("momentum_fallback")
    ]
    return {
        "attempts": len(attempts),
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
        await trial.sr.strategy_runner.start()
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
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await trial.sr.strategy_runner.stop()
            await trial.redis_cache.disconnect()
            await engine.dispose()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/status")
async def status():
    data = app.state.status.copy()
    shadow = data.pop("trial", None)
    async with app.state.factory() as db:
        return dict(
            **data,
            account="momentum-shadow",
            capital=80000,
            shadow=shadow,
            costs=app.state.costs,
            momentum=await audit(db),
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
