"""Research-only option replay. No live strategy registration or broker access."""

import asyncio
import json
import logging
import sqlite3
from collections import Counter, defaultdict
from datetime import date, timedelta
from statistics import mean
from types import SimpleNamespace

from app.core.paper_budget import budget_params
from app.db.models.instrument import OptionType
from app.research import budget_model as model
from app.research import data, sim
from app.research.budget_history import ONE, ROOT, candidates, local_records
from app.research.eight_review import save
from app.research.quant_entries import RETEST_RULES, RULES, delayed, scan
from app.research.quant_excursions import ARCHIVES, LAST, OUT, SPLIT, load, period
from app.runtime.context import using
from app.services.metrics.strategy_evidence import evaluate
from app.services.replay.ports_impl import ReplayClock
from app.services.trading import exit_plan as xp
from app.services.trading import fills, risk_gate
from app.services.trading.option_selector import (
    _candidate_sort_key,
    choose_expiry,
    score_candidate,
)
from app.services.trading.strategy_runner import VIX_MAX, VIX_MIN
from app.strategies.base import Direction

QTY = 65


def inputs(events):
    wanted = {(e["at"] - ONE).isoformat()[:16] for e in events}
    dates = {k[:10] for k in wanted}
    records, snapshots = asyncio.run(local_records())
    vix = {
        at.astimezone(data.IST).isoformat()[:16]: float(px) for at, px in records if px
    }
    with sqlite3.connect(
        (ROOT / "nifty_history.db").as_uri() + "?mode=ro", uri=True
    ) as db:
        vix.update(
            {
                ts[:16]: px
                for ts, px in db.execute(
                    "SELECT ts,close FROM candles WHERE token='99926017'"
                )
            }
        )
    quotes = defaultdict(dict)
    from app.research.quality import reason
    for ts, token, expiry, strike, kind, ltp, bid, ask, oi, volume in snapshots:
        minute = ts.astimezone(data.IST).isoformat()[:16]
        if minute[:10] in dates and not reason(minute, str(expiry), ltp, bid, ask):
            quotes[minute][str(token)] = (
                str(expiry),
                strike,
                kind,
                ltp,
                bid,
                ask,
                oi,
                volume,
                62 - ts.second - ts.microsecond / 1e6,
            )
    for path in ARCHIVES:
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
            for minute, token, *fields in db.execute("""
                SELECT minute,token,expiry,strike,opt,ltp,bid,ask,oi,volume_cum
                FROM opt_min WHERE underlying='NIFTY'"""):
                if reason(minute, fields[0], *fields[3:6]):
                    continue
                if minute[:10] in dates:
                    quotes[minute][str(token)] = (*fields, 2)
    for e in events:
        key = (e["at"] - ONE).isoformat()[:16]
        e.update(vix=vix.get(key), chain=quotes.get(key, {}))
    return quotes


def listed(e, p, recorded):
    at = e["at"]
    if recorded:
        dates = sorted({date.fromisoformat(row[0]) for row in e["chain"].values()})
    else:
        dates = [at.date() + timedelta(days=i) for i in range(1, 16)]
        dates = [
            d for d in dates if d.weekday() == (3 if d < data.EXPIRY_SWITCH else 1)
        ]
    return choose_expiry(
        dates, today=at.date(), now_t=at.time(), underlying="NIFTY", tp=p
    ).expiry


def recorded_contracts(e, expiry, p):
    call = e["plan"]["side"] == "BUY"
    result = []
    for token, (exp, k, kind, ltp, bid, ask, oi, vol, age) in e["chain"].items():
        if (
            exp != str(expiry)
            or kind != ("CE" if call else "PE")
            or not (bid and ask and ask > bid > 0)
        ):
            continue
        inst = SimpleNamespace(
            name="NIFTY",
            token=token,
            symbol=token,
            strike=float(k),
            lot_size=QTY,
            option_type=OptionType.CE if call else OptionType.PE,
        )
        tick = {
            "ltp": ltp,
            "best_bid": bid,
            "best_ask": ask,
            "oi": oi,
            "volume": vol,
            "ts": (e["at"] + timedelta(seconds=2 - age)).isoformat(),
        }
        c, _ = score_candidate(
            inst,
            e["spot"],
            tick,
            expiry,
            Direction.BUY if call else Direction.SELL,
            50,
            sl_pct=0.2,
            target_pct=0.4,
            tp=p,
            max_premium=p.capital * 0.4 / QTY,
        )
        if c and c.score >= p.min_score:
            result.append(c)
    return sorted(result, key=_candidate_sort_key, reverse=True)


def recorded_walk(e, session, c, stop, quotes, p, history=None):
    """First observed bid at the end of the trigger minute. Never bridge missing marks."""
    plan = xp.ExitPlan.from_dict(e["plan"])
    trail = (
        model.strategies.EMARSIPullback15mStrategy()
        if plan.strategy == model.STRATEGIES[0] and not plan.spot_target
        else None
    )
    for i, bar in enumerate(session.candles[e["idx"] :]):
        at = e["at"] + i * ONE
        mark = quotes.get(at.isoformat()[:16], {}).get(c.token)
        if not mark or bar["timestamp"] != at or mark[0] != str(c.expiry):
            return None
        _, _, _, last, bid, ask, _, _, age = mark
        if not last or not fills.quote_valid(bid, ask, age, p):
            return None
        reason = None
        for price in sim._path(bar, plan.side):
            reason = xp.tick_action(plan, price, None, at.time())
            if reason:
                break
        if not reason and trail and (at.minute + 1) % 5 == 0:
            today = session.candles[: e["idx"] + i + 1]
            trail.history = ((history or []) + today)[-500:]
            reason = trail.candle_exit(plan, today, {})
        if last <= stop:
            reason = "SL"
        if at.time() >= sim.SQUARE_OFF:
            reason = "EOD"
        if reason:
            sell, _ = fills.exit_fill(
                stop if reason == "SL" else last,
                last,
                bid,
                ask,
                age,
                xp.SPOT_TARGET_FILL if reason == xp.TARGET else reason,
                p,
            )
            return at, reason, sell, (bid + ask) / 2


def price_event(e, session, p, quotes, mode, history=None):
    at = e["at"]
    recorded = mode == "archive"
    if recorded and not e["chain"]:
        return "NO_CHAIN", []
    if not e["vix"] or not VIX_MIN <= e["vix"] <= VIX_MAX:
        return "VIX_OR_MISSING", []
    expiry = listed(e, p, recorded)
    if not expiry:
        return "NO_EXPIRY", []
    iv, width = e["vix"] / 100, 0.005 if mode == "wide" else 0.0025
    fraction = risk_gate.FractionDecision(
        method="FIXED_FRACTION", applied_fraction=0.4, base_amount=p.capital * 0.4
    )
    choices = (
        recorded_contracts(e, expiry, p)
        if recorded
        else model.contracts(e, at, expiry, iv, width, p, fraction, QTY)
    )
    signal = SimpleNamespace(exit_plan=e["plan"], sl_pct=0.2, target_pct=0.4)
    reason, options = "NO_CONTRACT", []
    for c in choices:
        gate = risk_gate.size_contract(
            signal, c, fraction=fraction, regime_multiplier=1, used=0, realised=0
        )
        if not gate.allowed:
            reason = gate.code.value
            continue
        entry = gate.context["expected_entry_fill"]
        sl = gate.context["stop_loss"]
        risk = gate.context["one_lot_risk_with_fees"]
        assert risk <= p.capital * 0.02 and entry * QTY <= p.capital * 0.4
        flat, _ = fills.exit_fill(c.ltp, c.ltp, c.bid, c.ask, 0, xp.SPOT_TARGET_FILL, p)
        cost = round(
            fills.expected_round_trip_cost(entry, QTY, 1, p) + (entry - flat) * QTY, 2
        )
        row = {
            "mode": mode,
            "period": period(at.date()),
            "strategy": e["name"],
            "at": at,
            "entry_time": at.strftime("%H:%M"),
            "trading_day": str(at.date()),
            "side": e["plan"]["side"],
            "spot": e["spot"],
            "level": e["plan"]["spot_stop"],
            "target": e["plan"]["spot_target"],
            "expiry": expiry,
            "strike": c.strike,
            "kind": c.option_type,
            "step": round(abs(c.strike - round(e["spot"] / 50) * 50) / 50),
            "buy": entry,
            "stop": sl,
            "planned": risk,
            "cost_est": cost,
            "score": round(c.score, 4),
        }
        options.append(row)
        outcome = (
            recorded_walk(e, session, c, sl, quotes, p, history)
            if recorded
            else model.walk(e, session, history or [], c, sl, iv, width, p)
        )
        if not outcome:
            row.update(exit_reason="UNPRICED")
            continue
        end, why, sell, mid = outcome
        if why == "DATA_END" or any(
            bar["timestamp"] != at + j * ONE
            for j, bar in enumerate(
                session.candles[e["idx"] : e["idx"] + (end - at) // ONE + 1]
            )
        ):
            row.update(exit_reason="UNPRICED")
            continue
        gross = round((sell - entry) * QTY, 2)
        broker = 2 * fills.brokerage(1, p)
        taxes = fills.statutory_charges(entry * QTY, sell * QTY, broker, p)
        net = fills.net_pnl(gross, broker, taxes)
        row.update(
            end=end,
            exit_reason=why,
            sell=sell,
            gross=gross,
            brokerage=broker,
            statutory=taxes,
            spread_slip=round(((entry - c.ltp) + (mid - sell)) * QTY, 2),
            net=net,
            r_net=round(net / ((entry - sl) * QTY), 4),
        )
    return ("ELIGIBLE" if options else reason), options


def fit(books):
    """Learn from training offers only. Each setup and strike has its own estimate."""
    groups = defaultdict(list)
    for _, _, options in books:
        for row in options:
            if row["mode"] == "base" and row["period"] == "train" and "net" in row:
                groups[row["strategy"], row["step"]].append(row)
    result = {}
    for (name, step), rows in sorted(groups.items()):
        result[f"{name}-{step}"] = {
            "n": len(rows),
            "days": len({r["trading_day"] for r in rows}),
            "mean_net": round(mean(r["net"] for r in rows), 2),
            "before_est_cost": round(mean(r["net"] + r["cost_est"] for r in rows), 2),
        }
    return result


def select(options, estimates):
    ranked = []
    for row in options:
        stats = estimates.get(f"{row['strategy']}-{row['step']}")
        if stats and stats["days"] >= 40:
            expected = round(stats["before_est_cost"] - row["cost_est"], 2)
            if expected > 0:
                ranked.append(dict(row, expected=expected))
    return max(ranked, key=lambda r: r["expected"], default=None)


def replay(books, p, policy, estimates):
    """A fresh fixed-capital book. No outcome may influence the entry that earns it."""
    trades, decisions = [], []
    day, blocked, changed, unknown = None, set(), False, False
    history = defaultdict(list)
    for e, reason, options in books:
        at, name = e["at"], e["name"]
        if at.date() != day:
            day, daily, count, busy, cool = at.date(), 0.0, 0, None, None
            if changed and policy != "diagnostic":
                blocked = {
                    k
                    for k, v in evaluate(trades, rule_since={}).items()
                    if v["status"] == "DISABLED_FOR_RESEARCH"
                }
            changed = False
        decision = {"at": at, "strategy": name, "policy": policy, "result": reason}
        decisions.append(decision)
        if not options:
            continue
        if unknown:
            decision["result"] = "BOOK_UNRESOLVED"
        elif busy and at <= busy:
            decision["result"] = "OPEN"
        elif count >= p.max_trades_per_day or daily <= -p.max_daily_loss:
            decision["result"] = "DAY_LIMIT"
        elif cool and at < cool:
            decision["result"] = "COOLDOWN"
        elif name in blocked:
            decision["result"] = "EVIDENCE"
        else:
            budget = p.capital * 0.4
            if policy != "diagnostic":
                w = [v for v in history[name] if v > p.r_flat_epsilon]
                l = [v for v in history[name] if v < -p.r_flat_epsilon]
                k = risk_gate.kelly_from_stats(len(w), len(l), sum(w), abs(sum(l)))
                if k != "FIXED_FRACTION":
                    frac = (
                        0
                        if k == "NO_EDGE"
                        else min(
                            p.kelly_cap_effective_pct / 100, p.kelly_multiplier * k[-1]
                        )
                    )
                    budget = min(budget, risk_gate.round_to_500(frac * p.capital))
            affordable = [
                r
                for r in options
                if r["buy"] * QTY <= budget
                and r["planned"] <= round(p.max_daily_loss + daily, 2)
            ]
            if not affordable:
                decision["result"] = "DAILY_OR_KELLY"
                continue
            trade = (
                select(affordable, estimates)
                if policy == "expected_net"
                else affordable[0]
            )
            if trade is None:
                decision["result"] = "NO_POSITIVE_ESTIMATE"
                continue
            trades.append(dict(trade, policy=policy))
            if "net" not in trade:
                decision["result"] = "UNPRICED_EXIT"
                unknown = True
                continue
            decision["result"] = "EXECUTED"
            count += 1
            busy = trade["end"]
            net = trade["net"]
            daily = round(daily + net, 2)
            history[name].append(trade["r_net"])
            cool = busy + p.post_loss_cooldown_minutes * ONE if net < 0 else None
            changed = True
    return trades, decisions


def summarize(rows):
    valid = [r for r in rows if "net" in r]
    peak = dd = eq = 0.0
    for row in valid:
        eq += row["net"]
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    return dict(
        entries=len(rows),
        priced=len(valid),
        wins=sum(r["net"] > 0 for r in valid),
        drawdown=round(dd, 2),
        **{
            k: round(sum(r[k] for r in valid), 2)
            for k in ("gross", "spread_slip", "brokerage", "statutory", "net")
        },
    )


def study(sessions, events, rules, folder):
    folder.mkdir(exist_ok=True)
    print(
        "Sessions",
        Counter(period(d) for d in sessions),
        "signals",
        len(events),
        flush=True,
    )
    quotes = inputs(events)
    p = budget_params(30000)
    clock = ReplayClock(events[0]["at"])
    summaries, ledger, log, contracts, signals = [], [], [], [], []
    with using(sim.research_context(clock, p)):
        for mode in ("base", "wide", "archive"):
            books = defaultdict(list)
            for e in events:
                at = e["at"]
                clock.set(at + timedelta(seconds=2))
                phase = period(at.date())
                if phase == "train" and mode != "base":
                    continue
                reason, options = price_event(
                    e, sessions[at.date()][0], p, quotes, mode
                )
                books[phase].append((e, reason, options))
                contracts.extend(options)
                signals.append(
                    {
                        "mode": mode,
                        "period": phase,
                        "at": at,
                        "strategy": e["name"],
                        "spot": e["spot"],
                        "stop": e["plan"]["spot_stop"],
                        "side": e["plan"]["side"],
                        "vix": e["vix"],
                        "parent": e.get("parent"),
                        "result": reason,
                        "eligible_contracts": len(options),
                    }
                )
            if mode == "base":
                estimates = fit(books["train"])
                lock = folder / "frozen.json"
                spec = {
                    "split": SPLIT,
                    "through": LAST,
                    "minimum_days": 40,
                    "estimates": estimates,
                }
                if lock.exists() and json.loads(lock.read_text()) != spec:
                    raise RuntimeError(
                        "Training data or estimates changed. Keep the frozen study separate."
                    )
                if not lock.exists():
                    lock.write_text(json.dumps(spec, indent=2))
            for phase in ("retest", "forward"):
                if not books[phase]:
                    continue
                print(mode, phase, Counter(r for _, r, _ in books[phase]), flush=True)
                for policy in ("diagnostic", "profile", "expected_net"):
                    trades, decisions = replay(books[phase], p, policy, estimates)
                    ledger.extend(trades)
                    log.extend(dict(r, mode=mode, period=phase) for r in decisions)
                    for name in (*rules, "ALL"):
                        subset = [
                            r for r in trades if name == "ALL" or r["strategy"] == name
                        ]
                        summaries.append(
                            dict(
                                mode=mode,
                                period=phase,
                                policy=policy,
                                strategy=name,
                                **summarize(subset),
                            )
                        )
    for name, rows in (
        ("summary", summaries),
        ("portfolio", ledger),
        ("decisions", log),
        ("offers", contracts),
        ("signals", signals),
    ):
        save(folder / (name + ".csv"), rows)


def main():
    logging.disable(logging.WARNING)
    sessions = load()
    parents = [
        e
        for e in json.loads((ROOT / "capital/signals.json").read_text())
        if e["at"][:10] <= LAST
    ]
    past = [s for d, (s, _) in sessions.items() if str(d) <= LAST]
    fresh = [s for d, (s, _) in sessions.items() if str(d) > LAST]
    if fresh:
        parents.extend(e for e in candidates(past[-3:] + fresh) if e["at"][:10] > LAST)
    events = [
        e
        for sig in parents
        for e in delayed(sig, *sessions[date.fromisoformat(sig["at"][:10])])
    ]
    study(
        sessions, sorted(events, key=lambda e: e["at"]), RETEST_RULES, OUT / "delayed"
    )
    study(
        sessions,
        [e for session, _ in sessions.values() for e in scan(session)],
        RULES,
        OUT,
    )


if __name__ == "__main__":
    main()
