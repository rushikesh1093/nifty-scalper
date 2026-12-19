"""Offline frequency and paused-strategy audit. No account or flag writes."""

import gzip
import json
import logging
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from unittest.mock import patch

from app.research import budget_model as b
from app.research import frequency80 as f
from app.research import metrics
from app.research.eight_review import save
from app.research.expansion_signals import OUT, PAUSED
from app.research.frequency_strikes import fallback
from app.research.pair_rules import EMA, MOM
from app.research.quant_excursions import SPLIT

MODES = {
    "profile": (1, 0.0025),
    "double_spread": (1, 0.005),
    "low_IV": (0.85, 0.0025),
    "high_IV": (1.15, 0.0025),
    "complete_sessions": (1, 0.0025),
}


def read_data():
    days = {}
    with gzip.open(OUT / "bars.json.gz", "rt") as src:
        for line in src:
            at, o, h, l, c = json.loads(line)
            at = datetime.fromisoformat(at)
            days.setdefault(at.date(), []).append(
                {"timestamp": at, "open": o, "high": h, "low": l, "close": c}
            )
    sessions, tail = {}, []
    for d, bars in days.items():
        sessions[d] = (b.data.Session(d, bars, missing_minutes=375 - len(bars)), tail)
        tail = (tail + bars)[-500:]
    assert len(sessions) == 745
    signals = json.loads((OUT / "signals.json").read_text())
    for e in signals:
        at = datetime.fromisoformat(e["at"])
        session, tail = sessions[at.date()]
        i = e["idx"]
        assert (
            session.candles[i]["open"] == e["opening"]
            and session.candles[i]["timestamp"] == at
        )
        assert session.candles[i - 1]["close"] == e["spot"]
        if i < 14 and not e["skip"]:
            prior = (tail + session.candles[:i])[-40:]
            if (
                len(prior) < 15
                or b.atr(
                    *[[bar[k] for bar in prior] for k in ("high", "low", "close")]
                )[-1]
                < b.ATR_MIN_NIFTY
            ):
                e["skip"] = "ATR"
        e["expiry"] = date.fromisoformat(e["expiry"]) if e["expiry"] else None
    return sessions, signals


def prepare(e, stop_minutes=None, target=None):
    plan = b.xp.ExitPlan.from_dict(e["signal"])
    if stop_minutes:
        end = e[("low" if plan.sign > 0 else "high") + str(stop_minutes)] - plan.sign
        plan.spot_stop = round((max if plan.sign > 0 else min)(end, plan.spot_stop), 2)
    if target:
        plan = replace(
            plan,
            target_r=target,
            spot_target=round(
                plan.spot_entry + target * (plan.spot_entry - plan.spot_stop), 2
            ),
        )
    if plan.validate():
        return None
    plan = plan.at_fill(e["opening"])
    if plan:
        return dict(
            e,
            plan=plan.to_dict(),
            rule=f"{e['minutes']}m_stop{stop_minutes}_target{target}",
        )


def select(
    signals,
    *,
    ema=(15,),
    afternoon=False,
    stop=None,
    mom="base",
    target=None,
    others=(),
    solo=False,
    hold=90,
):
    picked = {}
    for e in signals:
        name = e["name"]
        t = e["at"][11:16]
        if name in others:
            candidate = prepare(e)
        elif solo:
            continue
        elif name == EMA and e["minutes"] in ema and (afternoon or t < "11:30"):
            candidate = prepare(e, stop)
        elif name == MOM and mom != "off":
            active = "12:15" <= t <= "13:30"
            normal = t < "11:30" and e["vol"] == "NORMAL"
            late = t > "13:30"
            if not (
                active
                or (normal and mom in ("normal", "both"))
                or (late and mom in ("late", "both"))
            ):
                continue
            candidate = prepare(e, target=target)
            if candidate and hold != 90:
                candidate["plan"]["exit_at"] = (
                    datetime.fromisoformat(e["at"]) + timedelta(minutes=hold)
                ).strftime("%H:%M")
                candidate["rule"] += f"_hold{hold}"
        else:
            continue
        if not candidate:
            continue
        key = (e["at"], name)
        if key not in picked or picked[key]["minutes"] < e["minutes"]:
            picked[key] = candidate
    # Base strategies have priority when the same minute produces multiple signals.
    return sorted(
        picked.values(), key=lambda e: (e["at"], e["name"] in PAUSED, e["name"])
    )


@contextmanager
def engine(sessions):
    index = b.eight_strategy.BarIndex(
        [bar for s, _ in sessions.values() for bar in s.candles]
    )
    original = b.walk
    cache = {}

    def walk(e, session, history, c, stop, iv, width, p):
        key = (
            e["at"],
            e["name"],
            tuple(e["plan"].items()),
            e.get("reclaim"),
            e.get("premium_protection"),
            c.strike,
            c.expiry,
            stop,
            iv,
            width,
        )
        if key not in cache:
            cache[key] = original(e, session, history, c, stop, iv, width, p)
        return cache[key]

    with (
        patch.object(b.strategies, "resample", index),
        patch.object(b, "evaluate", f.cached_evidence()),
        patch.object(b, "walk", walk),
    ):
        yield


def cheaper_first(original, steps, scope, extra=False):
    def rank(e, at, expiry, iv, width, p, fraction, qty):
        if e["name"] not in scope:
            rank_other = fallback(original, (EMA, MOM)) if extra else original
            return rank_other(e, at, expiry, iv, width, p, fraction, qty)
        options = original(
            e,
            at,
            expiry,
            iv,
            width,
            replace(p, max_otm_strikes=2 if extra else steps),
            fraction,
            qty,
        )
        atm = round(e["spot"] / 50) * 50
        return sorted(options, key=lambda c: (abs(c.strike - atm) > 50 * steps, c.ltp))

    return rank


def run(
    sessions,
    signals,
    phase,
    mode="profile",
    extra=False,
    risk=False,
    capital=80000,
    diagnostic=False,
    cheaper=0,
    scope=(EMA, MOM),
    **cfg,
):
    events = select(signals, **cfg)
    events = [
        e
        for e in events
        if (phase == "full" or (e["at"][:10] < SPLIT) == (phase == "train"))
        and (
            mode != "complete_sessions"
            or not sessions[date.fromisoformat(e["at"][:10])][0].missing_minutes
        )
    ]
    if not events:
        return [], []
    contracts = fallback(b.contracts, (EMA, MOM)) if extra else b.contracts
    if cheaper:
        contracts = cheaper_first(b.contracts, cheaper, scope, extra)
    with patch.object(b, "contracts", contracts):
        return b.run(
            events,
            sessions,
            capital,
            mode,
            *MODES[mode],
            risk_kelly=risk,
            diagnostic=diagnostic,
        )


def stats(rows):
    values = [t["net"] for t in rows]
    daily = Counter()
    for t in rows:
        daily[t["trading_day"]] += t["net"]
    return dict(
        entries=len(rows),
        net=round(sum(values), 2),
        drawdown=metrics.max_drawdown(values),
        wins=sum(v > 0 for v in values),
        ex_best_day=round(sum(values) - max(daily.values(), default=0), 2),
        **{
            k: round(sum(t[k] for t in rows), 2)
            for k in ("gross", "brokerage", "statutory", "spread_slippage")
        },
    )


def audit(sessions, signals, configs, book, phases, modes):
    summary, trades, decisions = [], [], []
    for phase in phases:
        for mode in modes:
            for label, cfg in configs.items():
                rows, log = run(sessions, signals, phase, mode, **cfg)
                if label == "active" and phase != "train":
                    f.verify_reference(rows, phase, mode)
                desc = {"phase": phase, "mode": mode, "variant": label}
                info = stats(rows)
                summary.append(
                    dict(**desc, **info, **Counter(r["result"] for r in log))
                )
                if mode == "profile":
                    print(
                        phase,
                        label,
                        len(rows),
                        info["net"],
                        info["drawdown"],
                        flush=True,
                    )
                    trades.extend(dict(r, **desc) for r in rows)
                    decisions.extend(dict(r, **desc) for r in log)
            save(OUT / f"{book}-summary.csv", summary)
            if mode == "profile":
                save(OUT / f"{book}-trades.csv", trades)
                save(OUT / f"{book}-decisions.csv", decisions)
    return summary


def main():
    logging.disable(logging.WARNING)
    sessions, signals = read_data()
    with engine(sessions):
        solo = {n: {"others": (n,), "solo": True} for n in PAUSED}
        solo.update({EMA: {"mom": "off"}, MOM: {"ema": ()}})
        audit(
            sessions,
            signals,
            {"active": {}, **solo},
            "individual",
            ("full", "train", "retest"),
            MODES,
        )
        audit(
            sessions,
            signals,
            {n: {"others": (n,), "solo": True, "capital": 30000} for n in PAUSED},
            "individual30",
            ("full",),
            ("profile",),
        )
        audit(
            sessions,
            signals,
            {n: {"others": (n,), "solo": True, "diagnostic": True} for n in PAUSED},
            "ungated",
            ("full", "train", "retest"),
            ("profile", "double_spread"),
        )


if __name__ == "__main__":
    main()
