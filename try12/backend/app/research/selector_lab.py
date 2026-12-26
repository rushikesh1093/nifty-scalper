"""Research-only strike ranking. Never imported by a paper trading worker."""

from collections import defaultdict
from datetime import date, timedelta
from statistics import mean

from app.research import budget_model as b
from app.services.trading import fills
from app.services.trading import option_selector as sel

HOLD = {"MOMENTUM_BURST": 30, "EMA_RSI_PULLBACK_15M": 60, "AFTERNOON_CONTINUATION": 45}


def history(events, sessions):
    # One observation per strategy/day. Publish only after the day ends.
    samples = defaultdict(list)
    pending = {}
    previous = None
    timeline = {}
    for e in events:
        day = date.fromisoformat(e["at"][:10])
        if day != previous:
            for name, r in pending.items():
                samples[name].append(r)
            pending = {}
            previous = day
        name = e["name"]
        timeline[e["at"], name] = tuple(samples[name][-100:])
        if name in pending or e["skip"]:
            continue
        plan = e["plan"]
        start = plan["spot_entry"]
        distance = abs(start - plan["spot_stop"])
        if not distance:
            continue
        sign = 1 if plan["side"] == "BUY" else -1
        bars = sessions[day][0].candles
        n = HOLD[name]
        window = bars[e["idx"] : e["idx"] + n]
        if len(window) != n or window[-1]["timestamp"] - window[0][
            "timestamp"
        ] != timedelta(minutes=n - 1):
            continue
        target = (
            abs(plan["spot_target"] - start) / distance
            if plan.get("spot_target")
            else None
        )
        done = False
        for bar in window:
            for price in b.sim._path(bar, plan["side"]):
                move = sign * (price - start) / distance
                if move <= -1 or (target and move >= target):
                    move = -1 if move <= -1 else target
                    done = True
                    break
            if done:
                break
        pending[name] = move
    return timeline


def expiries(days):
    dates = sorted(d for d in b.data.expiry_days(sorted(days)) if d < max(days))
    if str(max(days)) == "2026-12-18":
        dates.extend([date(2026, 12, 22), date(2026, 12, 29)])
    return {day: [x for x in dates if 2 <= (x - day).days <= 14] for day in days}


def candidate(e, at, expiry, iv, width, p, fraction, qty, i, record=None):
    call = e["plan"]["side"] == "BUY"
    k = round(e["spot"] / 50) * 50 + (50 if call else -50) * i
    kind = "CE" if call else "PE"
    if record is None:
        mid, bid, ask = b.quote(e["plan"]["spot_entry"], k, at, expiry, call, iv, width)
        oi, vol = int(220000 / (1 + 0.25 * abs(i))), 4000 + 60 * e["idx"]
    else:
        mid, bid, ask, oi, vol = record
        if not mid or not bid or not ask or ask < bid:
            return None
    hf = sel._hard_filter(
        mid,
        bid,
        ask,
        oi,
        vol,
        e.get("sl_pct", 0.20),
        e.get("target_pct", 0.40),
        min_rr=p.min_rr,
        tick_age_s=2,
        max_premium=fraction.base_amount / qty,
        tp=p,
    )
    if not hf.passed:
        return None
    # Same factor weights and neutral history as the archive. The live scorer
    # explicitly disallows ITM, so only the research universe is widened here.
    liq = sel._score_liquidity(oi, vol)
    spread = sel._score_spread(bid, ask, mid)
    delta_score, delta = sel._score_delta(
        e["spot"], k, kind, (expiry - at.date()).days, iv
    )
    m = sel._score_moneyness(k, e["spot"], 50, kind)
    exp = sel._score_expiry(expiry)
    score = round(
        sel.W_LIQUIDITY * liq
        + sel.W_SPREAD * spread
        + sel.W_DELTA * delta_score
        + sel.W_MONEYNESS * m
        + sel.W_EXPIRY * exp
        + 50 * (sel.W_OI_CHANGE + sel.W_VOLUME_TREND + sel.W_PRICE_BEHAV),
        2,
    )
    if score < p.min_score:
        return None
    return sel.ScoredCandidate(
        str(k),
        f"LAB-{expiry}-{k}{kind}",
        k,
        kind,
        expiry,
        mid,
        bid,
        ask,
        round(200 * (ask - bid) / (ask + bid), 2),
        oi,
        0,
        vol,
        delta,
        iv * 100,
        qty,
        score,
        score_liquidity=liq,
        score_spread=spread,
        score_delta=delta_score,
        score_moneyness=m,
        score_expiry=exp,
        tick_age_s=2,
        filter_result=hf,
    )


def metrics(c, e, at, iv, width, p, samples):
    plan = e["plan"]
    spot = plan["spot_entry"]
    call = plan["side"] == "BUY"
    step = (1 if call else -1) * abs(plan["spot_stop"] - spot)
    t = at + timedelta(minutes=HOLD[e["name"]])
    entry = fills.entry_fill(c.ltp, c.bid, c.ask, 2, p)[0]
    loss = fills.plan_sl_pct(entry, e.get("sl_pct", 0.2), plan, c.delta_est, p)
    stop = fills.entry_levels(
        entry,
        loss,
        e.get("target_pct", 0.40),
        p.min_rr,
        premium_target_pts=plan.get("premium_target_pts"),
    )[0]
    fee = 2 * fills.brokerage(1, p)

    def pnl(move, scale=1):
        mid, bid, ask = b.quote(
            spot + move * step, c.strike, t, c.expiry, call, iv * scale, width
        )
        if mid < stop:
            mid = stop
            bid, ask = mid - max(0.05, width * mid), mid + max(0.05, width * mid)
        sell = fills.exit_fill(
            mid, mid, bid, ask, 0, "SL" if mid == stop else "TIME_EXIT", p
        )[0]
        taxes = fills.statutory_charges(entry * c.lot_size, sell * c.lot_size, fee, p)
        return fills.net_pnl(round((sell - entry) * c.lot_size, 2), fee, taxes)

    # Compress the historical distribution into at most 10 equal-count bins.
    ranked = sorted(samples)
    bins = (
        [
            mean(ranked[i * len(ranked) // 10 : (i + 1) * len(ranked) // 10])
            for i in range(10)
        ]
        if len(samples) >= 20
        else []
    )
    ev = (
        round(mean(pnl(v, k) for v in bins for k in (0.95, 1, 1.05)), 2)
        if bins
        else None
    )

    def price(s, when):
        years = (
            (c.expiry - when.date()).days + (930 - when.hour * 60 - when.minute) / 375
        ) / 365
        return b.bs_price(s, c.strike, years, iv, call)

    now = price(spot, at)
    target = (
        abs(plan["spot_target"] - spot) / abs(step) if plan.get("spot_target") else 2
    )
    return {
        "strike": c.strike,
        "mid": c.ltp,
        "expiry": str(c.expiry),
        "delta": round(c.delta_est, 3),
        "gamma": round(price(spot + 1, at) + price(spot - 1, at) - 2 * now, 5),
        "decay": round(price(spot, t) - now, 2),
        "minutes": HOLD[e["name"]],
        "up": pnl(target),
        "down": pnl(-1),
        "ev": ev,
        "n": len(samples),
        "score": c.score,
        "spread": c.spread_pct,
    }


def rank(e, at, expiry, iv, width, p, fraction, qty, variant, samples, calendar):
    dates = [expiry]
    if variant == "intelligent" and len(samples) >= 20:
        dates += [d for d in calendar[at.date()] if d > expiry][:1]
    pool = []
    for d in dates:
        for i in range(-1, 4):
            c = candidate(e, at, d, iv, width, p, fraction, qty, i)
            if c:
                detail = metrics(c, e, at, iv, width, p, samples)
                pool.append((c, detail))
    pool.sort(key=lambda pair: sel._candidate_sort_key(pair[0]), reverse=True)
    if variant == "intelligent" and len(samples) >= 20:
        pool.sort(key=lambda pair: pair[1]["ev"], reverse=True)
    return [c for c, _ in pool], [m for _, m in pool]


def fallback_choices(e, at, expiry, iv, width, p, fraction, qty):
    """Extra strikes only, same expiry, no changes to existing sizing limits."""
    steps = (-1, 3) if e["name"] == "EMA_RSI_PULLBACK_15M" else (-1, 2, 3)
    pool = [candidate(e, at, expiry, iv, width, p, fraction, qty, i) for i in steps]
    return sorted((c for c in pool if c), key=sel._candidate_sort_key, reverse=True)
