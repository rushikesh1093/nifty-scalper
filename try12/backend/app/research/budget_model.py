"""Modeled options study. Never combine with archived executions."""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
import json
import logging
from types import SimpleNamespace
from unittest.mock import patch

from app.core.paper_budget import budget_params, STRATEGIES
from app.db.models.instrument import OptionType
from app.research import eight_review, eight_strategy, sim, data
from app.research.budget_history import OUT, ROOT
from app.runtime.context import using
from app.services.metrics.strategy_evidence import evaluate
from app.services.replay.ports_impl import ReplayClock
from app.services.trading import exit_plan as xp, fills, risk_gate
from app.services.trading.option_selector import choose_expiry, score_candidate, _candidate_sort_key
from app.services.trading.regime_v2 import classify_v2
from app.services.trading.trial_retry import retry_eligible
from app.services.trading.strategy_runner import VIX_MIN, VIX_MAX, ATR_MIN_NIFTY
from app.strategies import strategies
from app.strategies.base import Direction
from app.strategies.indicators import atr
from scripts.make_synthetic_replay_db import bs_price, _tick

def contract_units(at, expiry, scenario):
    if scenario != "VINTAGE":
        return 65
    if at.date() < date(2024,4,26):
        return 50
    if expiry < date(2025,1,2) or expiry == date(2025,1,30):
        return 25
    return 75 if expiry <= date(2025,12,30) else 65


def quote(spot, strike, at, expiry, call, iv, width):
    remaining = (expiry-at.date()).days + max(0, 930-at.hour*60-at.minute)/375
    mid = max(.5, _tick(bs_price(spot, strike, remaining/365, iv, call)))
    half = max(.05, mid*width)
    return mid, _tick(mid-half), _tick(mid+half)


def contracts(e, at, expiry, iv, width, p, fraction, qty):
    atm = round(e["spot"]/50)*50
    call = e["plan"]["side"] == "BUY"
    ranked = []
    for step in range(p.max_otm_strikes+1):
        k = atm + (50 if call else -50)*step
        mid, bid, ask = quote(e["plan"]["spot_entry"], k, at, expiry, call, iv, width)
        inst = SimpleNamespace(name="NIFTY", token=str(k), symbol=f"MODEL-{expiry}-{k}",
                               option_type=OptionType.CE if call else OptionType.PE, strike=k, lot_size=qty)
        tick = dict(ltp=mid, best_bid=bid, best_ask=ask, iv=iv*100,
                    oi=int(220000/(1+.25*step)), volume=4000+60*e["idx"],
                    ts=at.isoformat())
        c, _ = score_candidate(inst, e["spot"], tick, expiry, Direction.BUY if call else Direction.SELL,
                               50, sl_pct=e.get("sl_pct", .20), target_pct=e.get("target_pct", .40),
                               tp=p, max_premium=fraction.base_amount/qty)
        if c and c.score >= p.min_score:
            ranked.append(c)
    return sorted(ranked, key=_candidate_sort_key, reverse=True)


def walk(e, session, history, c, stop, iv, width, p):
    plan = xp.ExitPlan.from_dict(e["plan"])
    rule_type = {STRATEGIES[0]: strategies.EMARSIPullback15mStrategy,
                 "CPR_VWAP": strategies.CPRVWAP,
                 "FIRST_CANDLE_BREAKOUT": strategies.FirstCandleBreakoutStrategy}.get(e["name"])
    rule = rule_type() if rule_type else None
    # Optional offline sensitivity. A raised stop takes effect on subsequent ticks.
    protection = e.get("premium_protection")
    armed = False
    candles = session.candles
    for j in range(e["idx"], len(candles)):
        bar = candles[j]
        at = bar["timestamp"]
        hold = (at - candles[e["idx"]]["timestamp"]).total_seconds() / 60
        for step, px in enumerate(sim._path(bar,plan.side)):
            action = xp.tick_action(plan,px,hold,at.time())
            if at.time() >= sim.SQUARE_OFF:
                action = "EOD_DELAYED" if at.time() > sim.SQUARE_OFF else "EOD"
            elif action and step:
                px = plan.spot_stop if action == xp.SPOT_SL else plan.spot_target
            mid,bid,ask = quote(px,c.strike,at,c.expiry,plan.sign>0,iv,width)
            if mid <= stop and action not in ("EOD", "EOD_DELAYED"):
                action = "SL"
                if step:  # Intraminute crossing, distinct from a gap through the stop.
                    bid,ask = _tick(stop-max(.05,stop*width)), _tick(stop+max(.05,stop*width))
                    mid = stop
            if action:
                break
            if protection and not armed and mid >= protection[0]:
                stop = max(stop, protection[1])
                armed = True
        if not action and rule and (plan.trail_atr or (at.minute+1)%5 == 0):
            rule.history = (history+candles[:j+1])[-500:]
            action = rule.candle_exit(plan,candles[:j+1],{})
        if not action and e.get("reclaim") and (at.minute+1)%5 == 0:
            # A failed downside break exits at the close of a completed five-minute bar.
            if (j >= e["idx"] + 4 and candles[j-4]["timestamp"] == at-timedelta(minutes=4)
                    and bar["close"] >= e["reclaim"]):
                action = xp.SETUP_FAILED
        if not action and j==len(candles)-1:
            action = "DATA_END"
        if action:
            reason = xp.SPOT_TARGET_FILL if action == xp.TARGET else action
            sell, _ = fills.exit_fill(mid,mid,bid,ask,0,reason,p)
            return at,action,sell,mid
    raise RuntimeError("missing exit")


def _ranked_contracts(choices, result, sizing_fallback, args):
    # The caller stops on the first valid fill. Never widen on quote or daily gates.
    yield from choices
    if sizing_fallback and result["result"] in ("SIZED_TO_ZERO", "STRATEGY_RISK_LIMIT"):
        alternatives = sizing_fallback(*args)
        if alternatives:
            result["fallback_reason"] = result["result"]
            yield from alternatives


def eligible_retry(event, original):
    if not original or (original["at"], original["strategy"]) != (event["at"], event["name"]):
        return False
    # Archived classify_v2 emits UNKNOWN whenever data_ok is false.
    return retry_eligible(
        underlying=event.get("underlying", "NIFTY"), strategy=event["name"],
        original_stop=original.get("original_stop"), stage=original.get("stage"),
        code=original.get("code"), clamp=original.get("binding_clamp"),
        data_ok=event.get("data_ok", event.get("vol") != "UNKNOWN"), vol=event.get("vol"),
    )


def exit_evidence(end, reason):
    """Keep the actual observation time even when no cutoff quote existed."""
    cutoff = datetime.combine(end.date(), sim.SQUARE_OFF, end.tzinfo)
    late = end > cutoff
    return dict(square_off_due=sim.SQUARE_OFF.strftime("%H:%M"),
                exit_delay_seconds=max(0, int((end - cutoff).total_seconds())),
                exit_timing="DELAYED" if late else "MISSING" if reason == "DATA_END" else "ON_TIME")


def run(events, sessions, capital, scenario, scale, width, *, diagnostic=False,
        risk_kelly=False, sizing_fallback=None):
    """Diagnostic books isolate entry/exit quality with fixed sizing and no evidence lock."""
    p = budget_params(capital)
    clock = ReplayClock(datetime.fromisoformat(events[0]["at"]))
    ledger, decisions = [], []
    book = defaultdict(list)
    day, busy, cooldown = None, None, None
    blocked, changed = set(), False
    opened = set()
    with using(sim.research_context(clock,p)):
        for e in events:
            at = datetime.fromisoformat(e["at"])
            name = e["name"]
            clock.set(at+timedelta(seconds=2))
            if day != at.date():
                day, daily, count, busy, cooldown = at.date(), 0., 0, None, None
                opened.clear()
                if changed and not diagnostic and scenario != "NO_AUTO_BLOCK":
                    blocked = {k for k,v in evaluate(ledger,rule_since={}).items()
                               if v['status']=='DISABLED_FOR_RESEARCH'}
                changed = False
            result = dict(scenario=scenario,capital=capital,at=e["at"],strategy=name)
            parent = decisions[-1] if decisions else None
            decisions.append(result)
            if e.get("trial_retry"):
                if not eligible_retry(e, parent):
                    result["result"] = "RETRY_INELIGIBLE"
                    continue
                result["original_rejection"] = parent["result"]
            else:
                result["original_stop"] = e.get("sl_pct", .20)
            reason = e["skip"]
            if busy and at <= busy:
                reason = "OPEN"
            elif count>=2 or daily <= -p.max_daily_loss:
                reason = "DAY_LIMIT"
            elif cooldown and at<cooldown:
                reason = "COOLDOWN"
            elif name in blocked:
                reason = "EVIDENCE"
            elif e.get("once") and name in opened:
                reason = "ALREADY_TRADED"
            elif e.get("first_only") and count:
                reason = "FIRST_ONLY"
            if reason:
                result["result"] = reason
                continue
            prior = book[name]
            wins = [v for v in prior if v>p.r_flat_epsilon]
            losses = [v for v in prior if v< -p.r_flat_epsilon]
            k = risk_gate.kelly_from_stats(len(wins),len(losses),sum(wins),abs(sum(losses)))
            frac = p.fixed_fraction_pct/100
            risk_budget = None
            if not diagnostic and k != "FIXED_FRACTION":
                if k == "NO_EDGE" or k[-1]<=0:
                    result["result"]="KELLY"
                    continue
                scaled = min(p.kelly_cap_effective_pct/100,p.kelly_multiplier*k[-1])
                if risk_kelly:
                    # Alternative study only. Kelly on R measures loss at the stop.
                    # The fixed premium, one-lot and per-trade limits still apply.
                    risk_budget = round(capital * scaled, 2)
                    result["kelly_risk_budget"] = risk_budget
                else:
                    frac = scaled
            fraction = risk_gate.FractionDecision(method="MODEL", applied_fraction=frac,
                                                 base_amount=risk_gate.round_to_500(frac*capital))
            result["premium_budget"]=fraction.base_amount
            result["decided_before"]=len(wins)+len(losses)
            iv = e["vix"]*scale/100
            qty = contract_units(at,e["expiry"],scenario)
            choices = contracts(e,at,e["expiry"],iv,width,p,fraction,qty)
            signal = SimpleNamespace(exit_plan=e["plan"],sl_pct=e.get("sl_pct", .20),
                                     target_pct=e.get("target_pct", .40))
            result["result"]="NO_CONTRACT"
            for c in _ranked_contracts(choices, result, sizing_fallback,
                                       (e, at, e["expiry"], iv, width, p, fraction, qty)):
                gate = risk_gate.size_contract(signal,c,fraction=fraction,regime_multiplier=1,
                                               used=0,realised=daily)
                result.update(stage=gate.stage.value, code=gate.code.value if gate.code else None,
                              binding_clamp=(gate.context or {}).get("binding_clamp"))
                if gate.allowed:
                    if gate.context["one_lot_risk_with_fees"] > e.get("risk_limit", capital):
                        # The paper gate reports the Afternoon cap as a risk clamp.
                        result.update(result="STRATEGY_RISK_LIMIT", stage="SIZING",
                                      code="SIZED_TO_ZERO", binding_clamp="max_risk_per_trade")
                        continue
                    if risk_budget is not None and gate.context["one_lot_risk_with_fees"] > risk_budget:
                        result["result"] = "KELLY_RISK"
                        continue
                    break
                result["result"] = gate.code.value
            else:
                continue
            session,tail = sessions[day]
            entry = gate.context["expected_entry_fill"]
            sl = gate.context["stop_loss"]
            walk_event = e
            if e.get("lock_r") is not None:
                risk = entry - sl
                walk_event = dict(e, premium_protection=(
                    round(entry + risk, 2), fills.floor_tick(entry + e["lock_r"] * risk)))
            end,why,sell,exit_mid = walk(walk_event,session,tail,c,sl,iv,width,p)
            gross = round((sell-entry)*qty,2)
            brok = 2*fills.brokerage(1,p)
            taxes = fills.statutory_charges(entry*qty,sell*qty,brok,p)
            net = fills.net_pnl(gross,brok,taxes)
            daily = round(daily+net,2)
            count += 1
            opened.add(name)
            busy = end
            cooldown = end+timedelta(minutes=p.post_loss_cooldown_minutes) if net < 0 else None
            result["result"]="FILLED"
            trade = dict(**result,trading_day=str(day),entry_time=at.strftime("%H:%M"),expiry=c.expiry,
                         strike=c.strike,kind=c.option_type,qty=qty,buy=entry,stop=sl,sell=sell,
                         exit_time=end.strftime("%H:%M"),exit_reason=why,gross=gross,
                         spread_slippage=round(((entry-c.ltp)+(exit_mid-sell))*qty,2),
                         brokerage=brok,statutory=taxes,net=net,r_net=round(net/((entry-sl)*qty),4),
                         planned=gate.context["one_lot_risk_with_fees"],
                         spot=e["plan"]["spot_entry"],spot_stop=e["plan"]["spot_stop"],
                         spot_target=e["plan"]["spot_target"],rule=e.get("rule","current"))
            assert trade["planned"] <= .02*capital and entry*qty<=.4*capital
            trade.update(exit_evidence(end, why))
            ledger.append(trade)
            book[name].append(trade["r_net"])
            changed = True
    return ledger, decisions


def main():
    logging.disable(logging.WARNING)
    dataset = eight_strategy.history(ROOT/"nifty_history.db",True)
    assert dataset.quality == json.loads((OUT/"coverage.json").read_text())
    events = json.loads((OUT/"signals.json").read_text())
    dates = [s.day for s in dataset.sessions]
    expiries = sorted(data.expiry_days(dates))
    # Extend the last week without assigning an early expiry at the data boundary.
    while expiries[-1] < dates[-1]+timedelta(days=14):
        expiries.append(expiries[-1]+timedelta(days=7))
    sessions,tail = {},[]
    for s in dataset.sessions:
        sessions[s.day] = s,tail
        tail = (tail+s.candles)[-500:]
    for e in events:
        at = datetime.fromisoformat(e["at"])
        session,tail = sessions[at.date()]
        today = session.candles[:e["idx"]]
        assert session.candles[e["idx"]]["timestamp"]==at
        e["expiry"] = choose_expiry(expiries,today=at.date(),now_t=at.time(),
                                    underlying="NIFTY",tp=budget_params(30000)).expiry
        e["skip"] = None
        if not e["expiry"]:
            e["skip"]="NO_EXPIRY"
        elif not e["vix"]:
            e["skip"]="MISSING_VIX"
        elif not VIX_MIN<=e["vix"]<=VIX_MAX:
            e["skip"]="VIX"
        elif atr(*[[b[key] for b in today] for key in ("high","low","close")])[-1] < ATR_MIN_NIFTY:
            e["skip"]="ATR"
        elif e["name"] == STRATEGIES[0] and classify_v2(today,(tail+today)[-500:]).vol == "LOW":
            e["skip"]="LOW_VOL"
    trades, decisions, summaries = [],[],[]
    index = eight_strategy.BarIndex([c for s in dataset.sessions for c in s.candles])
    with patch.object(strategies,"resample",index):
        for scenario,scale,width in [("VIX",1,.0025),("LOWER_IV",.85,.0025),("HIGHER_IV",1.15,.0025),
                                     ("WIDE",1,.005),("NO_AUTO_BLOCK",1,.0025),("VINTAGE",1,.0025)]:
            for capital in (30000,35000,40000):
                ledger,reasons = run(events,sessions,capital,scenario,scale,width)
                trades.extend(ledger)
                decisions.extend(reasons)
                for name in (*STRATEGIES,"PAIR"):
                    rows=[t for t in ledger if name=="PAIR" or t["strategy"]==name]
                    totals={key:round(sum(t[key] for t in rows),2) for key in
                            ("gross","brokerage","statutory","spread_slippage","net")}
                    eq,peak,dd=0.,0.,0.
                    for t in rows:
                        eq+=t["net"]
                        peak=max(peak,eq)
                        dd=min(dd,eq-peak)
                    summaries.append(dict(scenario=scenario,capital=capital,strategy=name,trades=len(rows),
                                          wins=sum(t["net"]>0 for t in rows),drawdown=round(dd,2),**totals))
                print(scenario,capital,len(ledger),totals["net"],Counter(r["result"] for r in reasons),flush=True)
    for file,rows in [("model-trades",trades),("model-decisions",decisions),("model-summary",summaries)]:
        eight_review.save(OUT/(file+".csv"),rows)


if __name__=="__main__":
    main()
