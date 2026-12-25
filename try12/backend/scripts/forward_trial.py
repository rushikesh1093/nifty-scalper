"""Dedicated, local-only paper comparison. Run from backend with python -m scripts.forward_trial."""

import asyncio
import logging
import os
import socket
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.db.base import AsyncSessionLocal
from app.db.models.paper_trade import PaperPosition, TradingConfig, TradingMode
from app.runtime.context import now_ist, using
from app.runtime.live import (
    DbRunControl,
    LiveInstruments,
    RedisMarketData,
    live_context,
)
from app.services.cache.redis_client import redis_cache
from app.services.replay.cli import create_sqlite_schema
from app.services.trading import paper_engine as pe
from app.services.trading import strategy_runner as sr
from app.services.trading.no_trade import ReasonCode, Stage
from app.services.trading.strategy_orchestrator import strategy_orchestrator

ROOT = Path(__file__).resolve().parents[1] / "forward_data"
RETRY = {"MOMENTUM_BURST", "AFTERNOON_CONTINUATION"}
TRIO = RETRY | {"EMA_RSI_PULLBACK_15M"}
log = logging.getLogger("forward")


def retry_signal(signal, stage, code, details, reading):
    if (
        signal.underlying == "NIFTY"
        and signal.strategy_name in RETRY
        and signal.sl_pct == 0.20
        and stage == Stage.SIZING
        and code == ReasonCode.SIZED_TO_ZERO
        and details.get("binding_clamp") == "max_risk_per_trade"
        and reading
        and reading.data_ok
        and reading.vol == "NORMAL"
    ):
        return replace(
            signal,
            sl_pct=0.15,
            indicators={
                **signal.indicators,
                "trial_retry": True,
                "original_lot_risk": details.get("one_lot_risk_with_fees"),
            },
        )


class RetrySizing(Exception):
    pass


class TrialEngine(pe.PaperEngine):
    async def _reject(self, signal, stage, code, reason, **kwargs):
        # Only reached after the normal ranked contract search has failed.
        retry = retry_signal(
            signal,
            stage,
            code,
            kwargs.get("context") or {},
            strategy_orchestrator.current_regime_v2(signal.underlying),
        )
        if retry:
            raise RetrySizing(retry)
        await super()._reject(signal, stage, code, reason, **kwargs)

    async def handle_signal(self, signal):
        try:
            return await super().handle_signal(signal)
        except RetrySizing as exc:
            retry = exc.args[0]
        log.warning(
            "Trial sizing retry %s %s", signal.strategy_name, signal.signal_time
        )
        # Repeat selection, freshness, all risk checks and the atomic entry guard.
        return await super().handle_signal(retry)


@asynccontextmanager
async def source():
    async with AsyncSessionLocal() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        yield db


class Instruments(LiveInstruments):
    async def instruments_for(self, db, underlying):
        async with source() as primary:
            return await super().instruments_for(primary, underlying)


class Market(RedisMarketData):
    """Only quote/candle/chain reads and the futures token pass through."""

    def __init__(self, cache):
        super().__init__(cache)
        self.local = {}

    async def get(self, key):
        if key.startswith("fut_token:"):
            return await super().get(key)
        value, expiry = self.local.get(key, (None, 0))
        if time.monotonic() < expiry:
            return value
        self.local.pop(key, None)

    async def set(self, key, value, ttl=60):
        now = time.monotonic()
        if len(self.local) >= 256:
            self.local = {k: v for k, v in self.local.items() if v[1] > now}
        self.local[key] = value, now + ttl

    async def delete(self, key):
        self.local.pop(key, None)

    async def publish_signal(self, strategy, signal):
        pass

    async def get_daily_candles(self, token, day):
        return None


def matching(row):
    return (
        row
        and row.mode == TradingMode.PAPER
        and not row.live_mode_confirmed
        and row.capital == 80000
        and row.max_daily_loss == 2400
        and row.max_lots_per_trade == row.max_open_positions == 1
        and row.max_trades_per_day == 2
        and row.open_exposure_cap_pct == 40
        and {k for k, v in (row.strategy_flags or {}).items() if v} == TRIO
    )


async def read_entry_block(client):
    response = await client.get("http://127.0.0.1:8000/health/entry")
    response.raise_for_status()
    payload = response.json()
    if isinstance(payload, dict) and "reason" in payload:
        if payload.get("allowed") is True and payload["reason"] is None:
            return None
        if payload.get("allowed") is False and isinstance(payload["reason"], str) and payload["reason"]:
            return payload["reason"]
    return "health_unavailable"


async def trial_entry_block():
    # Probe the primary at both entry gates. A dashboard poll cannot grant entry.
    async with httpx.AsyncClient(timeout=.8, trust_env=False) as client:
        return await read_entry_block(client)


class Control(DbRunControl):
    def __init__(self, factory):
        super().__init__(factory)
        self.worker_ok = None

    async def persisted_halt(self):
        if self.worker_ok is None or time.monotonic() - self.worker_ok > 25:
            return True, "Trial worker unavailable"
        try:
            async with source() as db:
                row = await db.get(TradingConfig, 1)
                if not matching(row) or row.study_phase or row.trading_halted:
                    return True, "Primary paused or configuration changed"
            return await super().persisted_halt()
        except Exception:
            log.exception("Cannot verify paper controls")
            return True, "Cannot verify paper controls"


async def prepare(factory):
    async with factory() as db:
        await db.execute(
            text(
                "CREATE TABLE IF NOT EXISTS comparison (id INTEGER PRIMARY KEY, since TEXT NOT NULL)"
            )
        )
        row = await db.get(TradingConfig, 1)
        if row is None:
            async with source() as primary:
                baseline = await primary.get(TradingConfig, 1)
                if not matching(baseline):
                    raise RuntimeError("Expected the 80k paper trio")
                skip = {
                    "used_capital",
                    "daily_trades_count",
                    "daily_trades_date",
                    "updated_at",
                    "halted_reason",
                    "halted_at",
                    "trading_halted",
                    "study_phase",
                }
                row = TradingConfig(
                    **{
                        c.name: getattr(baseline, c.name)
                        for c in TradingConfig.__table__.columns
                        if c.name not in skip
                    }
                )
            db.add(row)
            await db.execute(
                text("INSERT INTO comparison VALUES (1,:since)"),
                {"since": datetime.now(timezone.utc).isoformat()},
            )
            await db.commit()
        since = (
            await db.execute(text("SELECT since FROM comparison WHERE id=1"))
        ).scalar_one()
        if not matching(row):
            raise RuntimeError("Invalid trial configuration")
        rc = live_context(row, factory)
        p = rc.params.current()
        if not p.forward_trio or p.max_risk_per_trade_pct != 2:
            raise RuntimeError("Expected trio with 2% risk")
        return replace(
            rc,
            market=Market(redis_cache),
            instruments=Instruments(),
            control=Control(factory),
            entry_health=trial_entry_block,
        ), datetime.fromisoformat(since)


async def summary(db, since):
    rows = (
        await db.scalars(
            select(PaperPosition)
            .where(
                PaperPosition.run_id == "PAPER",
                PaperPosition.entry_time >= since,
                PaperPosition.strategy_name.in_(TRIO),
                PaperPosition.underlying == "NIFTY",
            )
            .order_by(PaperPosition.exit_time, PaperPosition.id)
        )
    ).all()
    closed = [r for r in rows if not r.is_open]
    net = peak = dd = 0
    for r in closed:
        net += r.net_pnl
        peak = max(net, peak)
        dd = max(dd, peak - net)

    def total(key):
        return round(sum(getattr(r, key) for r in closed), 2)

    return {
        "entries": len(rows),
        "open": len(rows) - len(closed),
        "closed": len(closed),
        "wins": sum(r.net_pnl > 0 for r in closed),
        "gross": total("gross_pnl"),
        "brokerage": total("brokerage"),
        "charges": total("statutory_charges"),
        "net": round(net, 2),
        "drawdown": round(dd, 2),
        "retries": sum(
            bool((r.entry_indicators or {}).get("trial_retry")) for r in rows
        ),
        "fallback": sum(r.entry_fill_source != "ASK" for r in rows),
        "strategies": {
            name: sum(r.strategy_name == name for r in rows) for name in sorted(TRIO)
        },
    }


async def refresh(app, rc, since):
    async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
        while True:
            try:
                block = await read_entry_block(client)
                async with source() as db:
                    main = await summary(db, since)
                async with rc.sessions() as db:
                    trial = await summary(db, since)
                now = now_ist()
                tasks = [
                    sr.strategy_runner._run_task,
                    sr.strategy_runner._eod_task,
                    pe.paper_engine._monitor_task,
                ]
                if any(t is None or t.done() for t in tasks):
                    raise RuntimeError("Worker loop stopped")
                rc.control.worker_ok = time.monotonic()
                halted, reason = await rc.control.persisted_halt()
                state = reason if halted else "Monitoring"
                if not halted and block:
                    state = f"Paper entry paused ({block})"
                if not halted and not sr.session_window_open(
                    now, settings.SESSION_START_IST, settings.SESSION_END_IST
                ):
                    state = "Waiting for weekday session"
                app.state.status = {
                    "state": state,
                    "since": since.astimezone(now.tzinfo),
                    "updated": now,
                    "current": main,
                    "trial": trial,
                    "pid": os.getpid(),
                }
            except Exception:
                rc.control.worker_ok = None
                log.exception("Comparison refresh failed")
                app.state.status = {
                    "state": "Comparison unavailable - new entries paused"
                }
            await asyncio.sleep(10)


@asynccontextmanager
async def lifespan(app):
    # This worker has its own Python interpreter. Never install in the API process.
    if __name__ != "__main__":
        raise RuntimeError("Use python -m scripts.forward_trial")
    settings.ALERT_TELEGRAM_BOT_TOKEN = None
    ROOT.mkdir(exist_ok=True)
    url = "sqlite+aiosqlite:///" + (ROOT / "comparison.sqlite3").as_posix()
    create_sqlite_schema(url)
    engine = create_async_engine(url, connect_args={"timeout": 15})
    factory = async_sessionmaker(engine, expire_on_commit=False)
    rc, since = await prepare(factory)
    await redis_cache.connect()
    with using(rc):
        pe.paper_engine = sr.paper_engine = TrialEngine()
        await sr.strategy_runner.start()
        app.state.status = {"state": "Starting"}
        task = asyncio.create_task(refresh(app, rc, since))
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await sr.strategy_runner.stop()
            await redis_cache.disconnect()
            await engine.dispose()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/status")
async def status():
    return app.state.status


@app.get("/")
async def dashboard():
    return FileResponse(Path(__file__).with_name("forward_trial.html"))


if __name__ == "__main__":
    # Reserve the loopback port before starting any trading task or creating the book.
    with socket.socket() as sock:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", 8018))
        uvicorn.Server(uvicorn.Config(app, access_log=False)).run(sockets=[sock])
