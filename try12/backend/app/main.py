"""
TradeMatrix — FastAPI application entry point.
"""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import settings
from app.core.logging import setup_logging
from app.db import replay_store
from app.db.base import AsyncSessionLocal
from app.runtime.context import bind
from app.runtime.live import live_context
from app.runtime.middleware import RuntimeContextMiddleware
from app.services.cache.redis_client import redis_cache
from app.services.trading.startup_checks import (
    StartupAssertionError, assert_paper_mode, run_startup_checks,
)
from app.services.market_data.market_manager import market_manager
from app.services.market_data.entry_health import entry_block, primary_entry_block
from app.api.routes import auth, market, instruments, trading
from app.api.routes.report import router as report_router
from app.api.routes.regime import router as regime_router
from app.api.routes.analytics import router as analytics_router
from app.api.routes.backtest import router as backtest_router
from app.services.backtest import jobs as backtest_jobs

setup_logging("DEBUG" if settings.DEBUG else "INFO", settings.LOG_DIR,
              settings.LOG_MAX_MB, settings.LOG_BACKUPS)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ── Startup ──────────────────────────────────────────────────────────────
    # Order is fixed by design §6.6. Nothing above the narrowed loop-start
    # `try` may sit inside a handler that catches Exception: the paper guard
    # must be able to stop the process (tests/test_lifespan_guard.py).
    logger.info("Starting %s...", settings.APP_NAME)

    from app.services.trading.strategy_runner import strategy_runner
    from app.services.market_data.study_collector import study_collector
    from app.services.trading.mode_manager import mode_manager

    # Connect Redis
    await redis_cache.connect()

    try:
        # 1. Paper preflight: raw-scalar read, BEFORE any ORM hydration of trading_config
        v = await assert_paper_mode(AsyncSessionLocal, allow_absent=True)
        if v:
            raise StartupAssertionError(v)
        cfg_row = await mode_manager.ensure_config(session_factory=AsyncSessionLocal)  # creates the row if absent
        await mode_manager.reconcile_used_capital(session_factory=AsyncSessionLocal)
        live = live_context(cfg_row, AsyncSessionLocal)   # builds RunConfig incl. mode
        from dataclasses import replace
        live = replace(live, evidence_account="original")
        bind(live)                                     # for tasks created below IN THIS TASK (loops, feed)
        await run_startup_checks(require_config_row=True)   # raises on violation
        app.state.runtime_context = live               # for request tasks, which do NOT inherit the
                                                       # lifespan task's context (R5 finding 1); set only
                                                       # after every check has passed
    except StartupAssertionError:
        logger.critical("Startup assertions failed -- refusing to start")  # violations already logged at ERROR
        await redis_cache.disconnect()
        raise                                           # propagates out of lifespan -> uvicorn exits non-zero
    except Exception as exc:                            # DB unreachable, etc.
        await redis_cache.disconnect()
        raise StartupAssertionError([f"startup could not prove paper mode: {exc!r}"]) from exc

    # 2. Market data: only after the guard has passed (login → instrument sync → feed)
    market_started = False
    try:
        await market_manager.startup()
        market_started = True
        try:                                            # logging only: never blocks startup
            from app.services.trading.option_selector import option_selector
            async with AsyncSessionLocal() as _db:
                await option_selector.log_startup_summary(_db)
        except Exception as exc:
            logger.warning("Option-selector startup summary unavailable: %s", exc)
    except Exception as exc:                            # unchanged tolerance: app may run feedless
        logger.error("MarketManager startup error: %s", exc, exc_info=True)
        logger.warning(
            "⚠️  App started WITHOUT live market feed. "
            "Check AngelOne credentials and Redis/Postgres connectivity."
        )

    # 2b. Capital sufficiency: WARNING only (blockers-plan item 6), never blocks startup
    try:
        from app.runtime.context import ctx, params
        from app.services.trading.capital_check import (
            REFERENCE_LOT_SIZE, capital_sufficiency_warnings,
        )
        lot_sizes: dict = {}
        lot_source: dict = {}
        async with AsyncSessionLocal() as _db:
            for _und, _ref_lot in REFERENCE_LOT_SIZE.items():
                _lot = None
                try:
                    _rows = await ctx().instruments.instruments_for(_db, _und)
                    _lot = next((r.lot_size for r in _rows if r.lot_size), None)
                except Exception as exc:
                    logger.debug("capital check: %s lot size unavailable: %s", _und, exc)
                    await _db.rollback()
                lot_sizes[_und] = _lot or _ref_lot
                lot_source[_und] = "instruments" if _lot else "reference"
        for _w in capital_sufficiency_warnings(ctx().cfg.capital, params(), lot_sizes,
                                               lot_source=lot_source):
            logger.warning("Capital check: %s", _w)
    except Exception as exc:
        logger.warning("capital check unavailable: %s", exc)

    # 3. Loops: the ONLY tolerant block left
    try:
        await strategy_runner.start()
        await study_collector.start()
        from app.services.market_data.tick_retention import tick_retention
        await tick_retention.start()
        from app.services.trading.iron_fly import IRON_FLY_BOOKS
        for book in IRON_FLY_BOOKS.values():
            await book.start()
    except Exception as exc:
        logger.error("Strategy runner startup error: %s", exc, exc_info=True)

    # ── AngelOne session keeper ───────────────────────────────────────────────
    # Checks the session every 5 min and renews it once it is 6 h old, so it never
    # passes the 7 h validity limit (the old loop slept 6 h before its first check
    # and then only acted on an already-expired session). It renews; it never
    # makes the first login (market_manager.startup and the feed do that).
    import asyncio as _asyncio
    from app.services.broker.angel_client import angel_client as _ac
    _token_refresh_task = _asyncio.create_task(_ac.run_session_keeper())

    # ── Admin key posture (design §17.4, §20.1) ───────────────────────────────
    from app.api.guards import ADMIN_ONLY_ENDPOINTS, admin_key_configured
    if not admin_key_configured():
        logger.warning(
            "ADMIN_API_KEY is not set: %s return 503 until it is. Engaging a halt "
            "(POST /api/v1/trading/halt) still works; releasing one needs a restart "
            "with a key.", ", ".join(ADMIN_ONLY_ENDPOINTS))

    # ── Study-phase gate warning ──────────────────────────────────────────────
    try:
        from app.services.trading.mode_manager import mode_manager as _mm
        _cfg = await _mm.get_config()
        if _cfg and _cfg.study_phase:
            logger.warning(
                "⚠️  STUDY PHASE IS ACTIVE — all strategy signals will be RECORDED "
                "but NO paper positions will be opened.  "
                "Set study_phase=false via the API when ready to trade."
            )
        else:
            logger.info("✅ Study phase OFF — paper engine will open positions on signals.")
        if not market_started:
            logger.warning(
                "⚠️  MARKET FEED IS DOWN — strategies will not receive candles. "
                "Fix credentials and restart, or POST /api/v1/market/feed/subscribe to reconnect."
            )
    except Exception:
        pass

    yield

    # ── Shutdown ─────────────────────────────────────────────────────────────
    logger.info("Shutting down %s...", settings.APP_NAME)
    await backtest_jobs.shutdown()      # persists a running job as CANCELLED; never raises
    await replay_store.dispose_all()
    _token_refresh_task.cancel()
    from app.services.trading.strategy_runner import strategy_runner
    from app.services.market_data.study_collector import study_collector
    await strategy_runner.stop()
    await study_collector.stop()
    from app.services.market_data.tick_retention import tick_retention
    await tick_retention.stop()
    from app.services.trading.iron_fly import IRON_FLY_BOOKS
    for book in IRON_FLY_BOOKS.values():
        await book.stop()
    await market_manager.shutdown()
    await redis_cache.disconnect()
    app.state.runtime_context = None    # nothing may run against a shut-down context


app = FastAPI(
    title=settings.APP_NAME,
    description="TradeMatrix market data, research and options trading API",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

# CORS — allow Next.js dev server on any localhost port (3000-3010)
# and common prod origins. Add CORS_ORIGINS to .env to extend.
_LOCALHOST_ORIGINS = [
    f"http://localhost:{p}" for p in range(3000, 3011)
] + [
    f"http://127.0.0.1:{p}" for p in range(3000, 3011)
]

# Registered BEFORE CORS: Starlette makes the last-added middleware outermost,
# so CORS wraps this one and its 503 still carries CORS headers (design §6.6).
app.add_middleware(RuntimeContextMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_LOCALHOST_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Routers
app.include_router(auth.router,        prefix="/api/v1")
app.include_router(market.router,      prefix="/api/v1")
app.include_router(instruments.router, prefix="/api/v1")
app.include_router(trading.router,     prefix="/api/v1")
app.include_router(report_router,      prefix="/api/v1")
app.include_router(regime_router,      prefix="/api/v1/regime")
app.include_router(analytics_router,   prefix="/api/v1")
app.include_router(backtest_router,    prefix="/api/v1")


@app.get("/")
async def root():
    return {"app": settings.APP_NAME, "status": "running", "docs": "/docs"}


@app.get("/health/entry")
async def paper_entry_health():
    from fastapi.responses import JSONResponse
    try:
        reason = await primary_entry_block()
    except Exception:
        reason = "health_unavailable"
    return JSONResponse({"allowed": reason is None, "reason": reason},
                        headers={"Cache-Control": "no-store"})


@app.get("/health/charts")
async def chart_health(offset: int = 0, limit: int = 24):
    from datetime import datetime
    from app.services.market_data.market_manager import market_manager, IST
    from app.services.market_data.chart_integrity import inspect_page
    return await inspect_page(market_manager, redis_cache, max(0, offset),
                              max(1, min(limit, 24)), datetime.now(IST))


@app.get("/health")
async def health():
    from app.services.market_data.tick_writer import tick_writer
    from app.services.market_data.market_manager import market_manager
    from app.services.market_data.feed import market_feed
    from app.services.broker.angel_client import _session, history_budget
    try:
        redis_ok = await redis_cache.health()
    except Exception:
        redis_ok = False
    try:
        feed_up = market_feed.is_connected
    except Exception:
        feed_up = False
    try:
        session_valid = _session.is_valid()
    except Exception:
        session_valid = False
    try:
        subs = market_feed.subscription_count
    except Exception:
        subs = 0
    delivery = market_feed.guard.status()
    publisher = market_manager.publisher.status()
    recovery = market_manager.recovery
    # A comparison-only HTTP failure is not a live socket outage. Keep
    # missing bars and unknown recovery failures fail-closed.
    history_errors = [v for v in recovery.values() if v.get("error")]
    clock = market_manager.clock.status()
    block = entry_block(redis_ok, feed_up, session_valid, delivery, publisher, clock, recovery)
    history_pending = any(v.get("waiting_for_anchor") or v.get("pending_tail")
                          or v.get("unconfirmed") or v.get("discrepancies")
                          for v in recovery.values())
    # Lifetime counters are evidence, not the current shared admission state.
    store = history_budget.store
    budget_state = (await store.health(settings.ANGEL_CLIENT_ID)
                    if redis_ok and store is not None else "unavailable")
    budget = history_budget.status()
    budget["state"] = budget_state
    from app.services.market_data.study_collector import study_collector
    charts = dict(market_manager.chart_seed)
    history_bad = (history_errors or history_pending or budget_state != "ok"
                   or budget["paused"] or charts.get("failed") or charts.get("error"))
    status = "ok" if block is None else "degraded"
    # Free space on the drive the backend runs from: a full disk stops Postgres
    # (the ticks table grows ~1 GB a trading day). Reported, never fatal.
    from app.services.market_data.tick_retention import free_disk_gb
    from pathlib import Path
    disk_free = free_disk_gb(Path("."))
    low_disk = disk_free is not None and disk_free < settings.LOW_DISK_WARN_GB
    if low_disk:
        from app.core.alerts import alert
        alert("low_disk", f"Low disk: {disk_free:.1f} GB free (warning below "
                          f"{settings.LOW_DISK_WARN_GB:.0f} GB)", throttle_s=3600)
    # Today's session-readiness check (startup / 09:00), as last run; never fatal.
    # GET /api/v1/trading/signals/diagnostics has the live, refreshed version.
    readiness: dict = {}
    try:
        from datetime import datetime
        from app.services.market_data.timestamps import IST
        from app.services.trading.strategy_runner import strategy_runner
        for u in ("NIFTY", "BANKNIFTY"):
            rep = strategy_runner.session_readiness(u, datetime.now(IST))
            if rep is not None:
                readiness[u] = {"ok": rep.ok, "checked_at": rep.checked_at.isoformat(),
                                "warnings": [w["code"] for w in rep.warnings]}
    except Exception:
        readiness = {}
    return {
        "status":          status,
        "entry_block": block,
        "history_status": "degraded" if history_bad else "loading" if charts.get("pending") else "ok",
        "chart_seed": charts,
        "chart_integrity_url": "/health/charts?offset=0&limit=24",
        "study_iv_last_attempt": dict(study_collector.iv_status),
        "history_budget": budget,
        "redis":           "ok" if redis_ok else "down",
        "feed_connected":  feed_up,
        "session_valid":   session_valid,
        "subscriptions":   subs,
        "sent_nfo": market_feed.sent_nfo(),
        "clock": clock,
        "delivery_audit": market_manager.audit.status(),
        "delivery": delivery, "publisher": publisher, "minute_recovery": recovery,
        "writer": {**tick_writer.diagnostics(),
                   "quote_rejections": market_manager.cache_rejections,
                   "future_quotes": market_manager.future_quotes,
                   "quote_failures": market_manager.cache_failures + publisher["failed"]},
        "disk_free_gb":    disk_free,
        "low_disk":        low_disk,
        "readiness":       readiness,
    }


@app.get("/alerts")
async def alerts(limit: int = 50):
    """The most recent operator alerts, newest first (in memory since the last
    start; logs/alerts.log keeps them all)."""
    from app.core.alerts import recent
    return {"alerts": recent(max(1, min(limit, 100)))}
