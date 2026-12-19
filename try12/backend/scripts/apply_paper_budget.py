"""Apply the approved ₹80,000 single-lot profile only to an idle paper account."""
import asyncio
from datetime import datetime, time

from sqlalchemy import select, func

from app.core.paper_budget import budget_columns, STRATEGIES, RISK_PCT
from app.db.base import AsyncSessionLocal, engine
from app.db.models.paper_trade import PaperPosition, TradingConfig, TradingMode
from app.runtime.live import IST, params_from_row
from app.strategies.names import paper_flags, paper_runtime_flags
from app.core.config import settings


async def main():
    try:
        now = datetime.now(IST)
        if now.weekday() < 5 and time(9) <= now.time() <= time(15, 35):
            raise ValueError("Apply outside trading hours")
        async with AsyncSessionLocal.begin() as db:
            row = (await db.execute(select(TradingConfig).where(TradingConfig.id==1)
                                    .with_for_update())).scalar_one()
            if row.mode != TradingMode.PAPER or row.live_mode_confirmed or row.trading_halted or row.study_phase:
                raise ValueError("Expected active paper mode")
            flags = paper_flags(row.strategy_flags)
            if not all(flags[name] for name in STRATEGIES):
                raise ValueError("Requested paper test pair no longer enabled")
            enabled = {name for name,on in flags.items() if on}
            trio = set(STRATEGIES) | {"AFTERNOON_CONTINUATION"}
            if enabled != set(STRATEGIES) and not (settings.PAPER_FORWARD_TRIO and enabled == trio):
                raise ValueError("Other paper strategy settings changed")
            if await db.scalar(select(func.count()).select_from(PaperPosition).where(
                    PaperPosition.run_id=="PAPER", PaperPosition.is_open.is_(True))):
                raise ValueError("Open paper position")
            updates = budget_columns(80000)
            if row.capital not in (30000, 80000):
                raise ValueError("Paper capital changed")
            for key, value in updates.items():
                setattr(row,key,value)
            p = params_from_row(row)
            if settings.PAPER_FORWARD_TRIO:
                if not p.forward_trio:
                    raise ValueError("Missing paper confirmations")
                row.strategy_flags = paper_runtime_flags({key: key in trio for key in flags})
            print("Paper strategies", sorted(k for k, on in paper_flags(row.strategy_flags).items() if on))
            errors = p.validate()
            if errors or p.partial_exit_enabled or p.max_risk_per_trade_pct != RISK_PCT:
                raise ValueError(f"Invalid risk settings {errors}")
            if not p.momentum_2r or not p.ema_rsi_morning_only or p.max_option_buys_per_day != 2:
                raise ValueError("Unexpected strategy parameters")
        print("Saved single-lot paper profile",updates)
    finally:
        await engine.dispose()


if __name__=="__main__":
    asyncio.run(main())
