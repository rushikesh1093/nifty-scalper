"""Short read-only snapshots. Never start a trading context or hold SQLite while querying Postgres."""

from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db.base import AsyncSessionLocal
from app.db.models.instrument import Instrument
from app.db.models.paper_trade import PaperPosition, StrategySignal, TradingConfig
from app.db.models.risk import CycleStats, NoTradeDecision, PositionEvent
from app.db.models.tick import Tick
from app.services.market_data.timestamps import IST
from scripts.observer_metrics import NAMES, excursions, local, scenario

TRIAL = Path(__file__).resolve().parents[1] / "forward_data" / "comparison.sqlite3"


@asynccontextmanager
async def primary():
    async with AsyncSessionLocal() as db:
        await db.execute(
            text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        )
        await db.execute(text("SET LOCAL statement_timeout='1800ms'"))
        yield db


def readonly(path):
    return create_async_engine(
        "sqlite+aiosqlite:///" + path.resolve().as_uri() + "?mode=ro&uri=true",
        poolclass=NullPool,
        connect_args={"timeout": 0.15},
    )


@asynccontextmanager
async def trial(engine):
    async with async_sessionmaker(engine)() as db:
        await db.execute(text("PRAGMA query_only=ON"))
        await db.execute(text("BEGIN"))
        yield db


def stamp(t):
    return local(t).isoformat() if t else None


def profile(row):
    keys = [
        "capital",
        "max_daily_loss",
        "max_daily_loss_pct",
        "max_open_positions",
        "max_lots_per_trade",
        "max_trades_per_day",
        "fixed_fraction_pct",
        "open_exposure_cap_pct",
        "losing_streak_halt_n",
        "strategy_streak_halt_n",
        "post_loss_cooldown_minutes",
        "min_rr",
        "stale_tick_seconds",
        "square_off_time",
        "entry_cutoff_buffer_min",
        "slippage_pct",
    ]
    return {
        **{k: getattr(row, k) for k in keys},
        "mode": row.mode.value,
        "enabled": sorted(k for k, v in (row.strategy_flags or {}).items() if v),
    }


def pct(diff, px):
    return round(100 * diff / px, 3) if diff is not None and px else None


def position(p, label, events):
    return {
        "id": f"{label}-P{p.id}",
        "signal": f"{label}-S{p.signal_id}",
        "strategy": p.strategy_name,
        "token": p.token,
        "symbol": p.symbol,
        "qty": p.quantity,
        "strike": p.strike,
        "expiry": str(p.expiry),
        "entry": stamp(p.entry_time),
        "exit": stamp(p.exit_time),
        "open": p.is_open,
        "buy": p.actual_entry,
        "sell": p.actual_exit,
        "stop": p.stop_loss,
        "initial_stop": p.initial_stop_loss,
        "target": p.target,
        "entry_source": p.entry_fill_source,
        "exit_source": p.exit_fill_source,
        "entry_slip": pct(p.entry_slippage, p.entry_price),
        "exit_slip": pct(p.exit_slippage, p.exit_price),
        "minutes": p.hold_minutes,
        "gross": p.gross_pnl,
        "net": None if p.is_open else p.net_pnl,
        "tax": p.statutory_charges,
        "brokerage": p.brokerage,
        "reason": p.exit_reason,
        "risk": round((p.initial_risk or 0) * p.quantity, 2),
        "premium": p.trade_amount_used,
        "sizing": p.sizing_detail,
        "r": p.r_multiple_net if p.r_source == "ENTRY" else None,
        "retry": bool((p.entry_indicators or {}).get("trial_retry")),
        "events": events,
        "ticks": 0,
        **excursions(p.actual_entry, p.quantity, None, None, None),
    }


async def snapshot(db, label, since, now):
    cfg = await db.get(TradingConfig, 1)
    start = since.astimezone(timezone.utc)
    today = now.date()
    midnight = datetime.combine(today, datetime.min.time(), IST).astimezone(
        timezone.utc
    )
    ps = (
        await db.scalars(
            select(PaperPosition)
            .where(
                PaperPosition.run_id == "PAPER",
                or_(PaperPosition.entry_time >= start, PaperPosition.is_open.is_(True)),
            )
            .order_by(PaperPosition.entry_time)
        )
    ).all()
    events = defaultdict(list)
    if ps:
        for e in await db.scalars(
            select(PositionEvent)
            .where(
                PositionEvent.run_id == "PAPER",
                PositionEvent.position_id.in_([p.id for p in ps]),
            )
            .order_by(PositionEvent.occurred_at)
        ):
            events[e.position_id].append(
                {
                    "at": stamp(e.occurred_at),
                    "event": e.event_type,
                    "price": e.price,
                    "from": e.from_value,
                    "to": e.to_value,
                }
            )
    positions = [position(p, label, events[p.id]) for p in ps]
    linked = {p.signal_id: (p, x) for p, x in zip(ps, positions)}
    s, d = StrategySignal, NoTradeDecision
    rows = await db.execute(
        select(s, d)
        .outerjoin(d, (s.no_trade_decision_id == d.id) & (d.run_id == "PAPER"))
        .where(
            s.run_id == "PAPER",
            s.signal_time >= start,
            s.underlying == "NIFTY",
            s.strategy_name.in_(NAMES),
        )
        .order_by(s.signal_time)
    )
    rows = rows.all()
    signals = []
    for sig, decision in rows:
        p, x = linked.get(sig.id, (None, None))
        plan = sig.exit_plan or {}
        scores = sig.score_breakdown or []
        cases = []
        if p and p.expiry and plan.get("spot_stop") and sig.spot_price:
            for c in scores:
                result = scenario(
                    c,
                    sig.spot_price,
                    p.expiry,
                    local(sig.signal_time),
                    p.lot_size,
                    abs(sig.spot_price - plan["spot_stop"]),
                )
                if result:
                    cases.append(result)
        signals.append(
            {
                "id": f"{label}-S{sig.id}",
                "at": stamp(sig.signal_time),
                "strategy": sig.strategy_name,
                "direction": sig.direction.value,
                "spot": sig.spot_price,
                "status": sig.status.value,
                "stage": decision.stage if decision else None,
                "code": decision.code if decision else None,
                "reason": decision.reason if decision else sig.skip_reason,
                "rejected": sig.selection_rejections or {},
                "scores": scores,
                "cases": cases,
                "symbol": sig.suggested_symbol,
                "expiry": sig.expiry_reason,
                "plan": plan,
                "shadow_r": sig.shadow_r_net if label == "current" else None,
                "shadow_exit": sig.shadow_exit if label == "current" else None,
                "trade": x,
            }
        )
    gates = await db.execute(
        select(d.stage, d.code, func.count())
        .where(
            d.run_id == "PAPER",
            d.trading_day == today,
            d.decided_at >= max(midnight, start),
            or_(d.underlying == "NIFTY", d.underlying.is_(None)),
            or_(d.strategy_name.in_(NAMES), d.strategy_name.is_(None)),
        )
        .group_by(d.stage, d.code)
    )
    cycle = await db.scalar(
        select(CycleStats).where(
            CycleStats.run_id == "PAPER",
            CycleStats.underlying == "NIFTY",
            CycleStats.trading_day == today,
        )
    )
    guards = []
    if cfg.trading_halted or cfg.study_phase or cfg.live_mode_confirmed:
        guards.append("Account controls require review")
    if (
        cfg.mode.value != "PAPER"
        or cfg.capital != 80000
        or set(profile(cfg)["enabled"]) != NAMES
    ):
        guards.append("Paper profile differs from the forward test")
    if (
        abs(sum(p.trade_amount_used or 0 for p in ps if p.is_open) - cfg.used_capital)
        > 0.01
    ):
        guards.append("Open premium differs from the displayed capital cache")
    ids = {s["id"] for s in signals}
    for t in positions:
        if t["open"] and (t["qty"] <= 0 or t["expiry"] < str(today)):
            guards.append(t["id"] + " invalid contract or quantity")
        if (t["premium"] or 0) > cfg.capital * cfg.open_exposure_cap_pct / 100:
            guards.append(t["id"] + " above exposure limit")
        if t["signal"] not in ids:
            guards.append(t["id"] + " has no matching trio signal in this window")
    if len({p.signal_id for p in ps if p.signal_id is not None}) < sum(
            p.signal_id is not None for p in ps):
        guards.append("Multiple positions linked to one signal")
    for sig, _ in rows:
        if sig.trade_id is not None and (
                sig.id not in linked or linked[sig.id][0].id != sig.trade_id):
            guards.append(f"{label}-S{sig.id} inconsistent position link")
    for s in signals:
        if s["status"] in ("SELECTED", "ENTERED") and not s["trade"]:
            guards.append(s["id"] + " missing position")
    return {
        "profile": profile(cfg),
        "positions": [
            t
            for t in positions
            if local(t["entry"]) >= since and t["strategy"] in NAMES
        ],
        "signals": signals,
        "guards": guards,
        "gates": [{"stage": a, "code": b, "count": c} for a, b, c in gates],
        "cycle": stamp(cycle.last_cycle_at) if cycle else None,
        "evaluated": cycle.strategies_evaluated if cycle else 0,
    }


async def marks(db, t, now):
    # Rolling tick archive, actual receive timestamps, positive uncrossed bids.
    q = select(
        func.max(Tick.best_bid),
        func.min(Tick.best_bid),
        func.count(),
        func.min(Tick.timestamp),
        func.max(Tick.timestamp),
    ).where(
        Tick.token == t["token"],
        Tick.timestamp >= local(t["entry"]),
        Tick.timestamp <= (local(t["exit"]) if t["exit"] else now),
        Tick.best_bid > 0,
        Tick.best_ask >= Tick.best_bid,
    )
    hi, lo, n, first, last = (await db.execute(q)).one()
    return {
        "ticks": n,
        "first_tick": stamp(first),
        "last_tick": stamp(last),
        **excursions(t["buy"], t["qty"], hi, lo, t["net"]),
    }


async def universe(db, name, spot, day):
    i = Instrument
    step = 50 if name == "NIFTY" else 100
    atm = round(spot / step) * step
    where = (
        i.instrument_type == "OPTIDX",
        i.name == name,
        i.is_active.is_(True),
        i.exchange == "NFO",
        i.expiry >= day,
    )
    exps = (
        await db.scalars(
            select(i.expiry).where(*where).distinct().order_by(i.expiry).limit(2)
        )
    ).all()
    contracts = (
        await db.execute(
            select(i.token, i.lot_size, i.strike, i.option_type, i.expiry).where(
                *where,
                i.expiry.in_(exps),
                i.strike.between(atm - step * 10, atm + step * 10),
            )
        )
    ).all()
    return contracts
