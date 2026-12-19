"""Collect completed-bar plans for the paper menu, independently of fills."""

import gzip
import json
import logging
from collections import Counter
from dataclasses import replace
from datetime import datetime, time, timedelta
from unittest.mock import patch

from app.research import budget_model as b
from app.research import frequency80 as f
from app.research import pair80 as base
from app.research import quant_review as qr
from app.research.budget_history import ONE, ROOT
from app.research.pair_rules import EMA, MOM
from app.research.quant_excursions import LAST, load
from app.runtime.context import using
from app.services.market_data.prev_session import resolve
from app.strategies.names import PAPER_NAMES
from app.strategies.pair_confirmation import confirm_trend

OUT = ROOT / "expansion80"
PAUSED = tuple(n for n in PAPER_NAMES if n not in (EMA, MOM))


def collect(sessions):
    p = replace(b.budget_params(80000), ema_rsi_morning_only=False)
    rules = [r for r in b.strategies.build_strategies() if r.name in PAUSED]
    for minutes in (5, 10, 15):
        rule = b.strategies.EMARSIPullback15mStrategy()
        rule.BAR_MINUTES = minutes
        rule.WINDOW = (time(9, 30), time(14, 15))
        rules.append(rule)
    mom = b.strategies.MomentumBurstStrategy()
    mom.WINDOW = (time(10), time(14, 15))
    rules.append(mom)
    clock = b.ReplayClock(datetime.fromisoformat("2000-01-01T00:00:00+05:30"))
    pday = None
    result = []
    with using(b.sim.research_context(clock, p)):
        for day, (s, tail) in sessions.items():
            levels = resolve(day, pday.candles).levels if pday else None
            pday = s
            for rule in rules:
                if getattr(rule, "NEEDS_PREV_SESSION", False):
                    rule.set_prev_session(day, levels)
            for i in range(10, len(s.candles)):
                at = s.candles[i]["timestamp"]
                if at.minute % 5 or at.time() > time(14, 15):
                    continue
                if s.candles[i - 1]["timestamp"] + ONE != at:
                    continue
                clock.set(at + timedelta(seconds=2))
                today = s.candles[:i]
                history = (tail + today)[-500:]
                for r in rules:
                    if i < (
                        getattr(r, "MIN_TODAY_CANDLES", None) or 20
                    ) or not b.sim._evaluates_at(r, at):
                        continue
                    if r.name == "FIRST_CANDLE_BREAKOUT" and at.time() > r.LAST_BAR_END:
                        continue
                    if hasattr(r, "start") and not r.start <= at.time() <= r.end:
                        continue
                    r.history = history
                    sig = b.sim.run_sync(r.evaluate(today, {}))
                    if not sig or b.sim._blocked(at.time()):
                        continue
                    plan = b.xp.ExitPlan.from_dict(sig.exit_plan)
                    if r.name in p.pe_only_strategies and plan.sign > 0:
                        continue
                    if r.name in (EMA, MOM) and not f.confirmation_time(today):
                        continue
                    if r.name == EMA:
                        # Apply the same confirmation after lunch as in the morning.
                        plan = confirm_trend(plan, history, at)
                        if not plan:
                            continue
                    if r.name == MOM:
                        plan = replace(
                            plan,
                            target_r=2.5,
                            exit_at=(at + 90 * ONE).strftime("%H:%M"),
                            spot_target=round(
                                plan.spot_entry
                                + 2.5 * (plan.spot_entry - plan.spot_stop),
                                2,
                            ),
                        )
                    result.append(
                        {
                            "at": at,
                            "idx": i,
                            "name": r.name,
                            "spot": sig.spot_price,
                            "signal": plan.to_dict(),
                            "sl_pct": sig.sl_pct,
                            "target_pct": sig.target_pct,
                            "minutes": r.BAR_MINUTES,
                            "once": r.name in PAUSED,
                            "vol": b.classify_v2(today, history).vol,
                        }
                    )
    return result


def export_bars(sessions):
    with gzip.open(OUT / "bars.json.gz", "wt") as target:
        for session, _ in sessions.values():
            for bar in session.candles:
                target.write(
                    json.dumps(
                        [
                            bar["timestamp"].isoformat(),
                            *[bar[k] for k in ("open", "high", "low", "close")],
                        ]
                    )
                    + "\n"
                )


def main():
    logging.disable(logging.WARNING)
    OUT.mkdir(exist_ok=True)
    sessions = {d: v for d, v in load().items() if str(d) <= LAST}
    assert len(sessions) == 745
    export_bars(sessions)
    index = b.eight_strategy.BarIndex(
        [bar for s, _ in sessions.values() for bar in s.candles]
    )
    with patch.object(b.strategies, "resample", index):
        events = collect(sessions)
    print(Counter((e["name"], e["minutes"]) for e in events), flush=True)
    qr.inputs(events)
    for e in events:
        e["at"] = e["at"].isoformat()
        e["has_chain"] = bool(e.pop("chain"))
    for e, today, history, entry in base.screen(sessions, events):
        e["expiry"] = str(e["expiry"]) if e["expiry"] else None
        e["opening"] = entry["open"]
        for n in (5, 10, 15):
            e[f"low{n}"] = min(c["low"] for c in today[-n:])
            e[f"high{n}"] = max(c["high"] for c in today[-n:])
    (OUT / "signals.json").write_text(json.dumps(events))
    print("Saved", len(events), flush=True)


if __name__ == "__main__":
    main()
