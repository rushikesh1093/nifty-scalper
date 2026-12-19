"""Pure reporting calculations. No runner imports or order dispatch."""

import math
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from statistics import mean

from app.core.trading_params import TradingParams
from app.services.market_data.chain_snapshots import _bs_price, option_greeks
from app.services.market_data.timestamps import IST
from app.services.trading import fills

P = TradingParams()
NAMES = {"MOMENTUM_BURST", "EMA_RSI_PULLBACK_15M", "AFTERNOON_CONTINUATION"}


def local(t):
    if isinstance(t, str):
        t = datetime.fromisoformat(t)
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(IST)


def avg(values):
    xs = [x for x in values if x is not None]
    return round(mean(xs), 3) if xs else None


def excursions(price, qty, high, low, net):
    if high is None or low is None:
        return {"mfe": None, "mae": None, "capture": None}
    mfe = round(max(0, high - price) * qty, 2)
    return {
        "mfe": mfe,
        "mae": round(max(0, price - low) * qty, 2),
        "capture": round(100 * net / mfe, 1) if mfe and net is not None else None,
    }


def metrics(rows):
    closed = sorted(
        [x for x in rows if x.get("net") is not None and x.get("exit")],
        key=lambda x: x["exit"],
    )
    net = peak = dd = plus = minus = 0
    peak_at = longest = None
    for x in closed:
        v = x["net"]
        plus += max(0, v)
        minus += max(0, -v)
        net += v
        peak_at = peak_at or x["entry"]
        dd = max(dd, peak - net)
        longest = max(
            longest or 0,
            (local(x["exit"]) - local(peak_at)).total_seconds() / 60
            if peak > net or peak > net - v
            else 0,
        )
        if net >= peak:
            peak, peak_at = net, x["exit"]

    def total(k):
        return round(sum(x.get(k, 0) or 0 for x in closed), 2)

    return {
        "entries": len(rows),
        "open": sum(x["open"] for x in rows),
        "closed": len(closed),
        "gross": total("gross"),
        "brokerage": total("brokerage"),
        "tax": total("tax"),
        "net": round(net, 2),
        "expectancy": avg(x["net"] for x in closed),
        "win_pct": avg(100 * int(x["net"] > 0) for x in closed),
        "profit_factor": round(plus / minus, 3) if minus else None,
        "drawdown": round(dd, 2),
        "drawdown_minutes": round(longest or 0),
        "sampled": sum(x.get("mfe") is not None for x in closed),
        "months": {
            m: round(sum(x["net"] for x in closed if x["exit"][:7] == m), 2)
            for m in sorted({x["exit"][:7] for x in closed})
        },
        "retry_count": sum(bool(x.get("retry")) for x in closed),
        "retry_net": round(sum(x["net"] for x in closed if x.get("retry")), 2),
        "drawdown_pct": round(dd / 80000 * 100, 3),
        **{
            k: avg(x.get(k) for x in closed)
            for k in (
                "mfe",
                "mae",
                "capture",
                "r",
                "minutes",
                "entry_slip",
                "exit_slip",
            )
        },
    }


def compare(a, b):
    def keys(rows):
        keys = {}
        for r in rows:
            key = (r["at"][:16], r["strategy"], r["direction"])
            keys.setdefault(key, []).append(r)
        return keys

    left, right = keys(a), keys(b)
    counts = Counter()
    pairs = []
    for k in sorted(left.keys() | right.keys()):
        xs, ys = left.get(k, []), right.get(k, [])
        if len(xs) > 1 or len(ys) > 1:
            counts["ambiguous"] += 1
            continue
        x, y = (xs or [None])[0], (ys or [None])[0]
        l, r = bool(x and x["trade"]), bool(y and y["trade"])
        group = (
            "both"
            if l and r
            else "current_only"
            if l
            else "trial_only"
            if r
            else "neither"
        )
        counts[group] += 1
        if (
            l
            and not r
            and y
            and y.get("code") in ("MAX_OPEN_POSITIONS", "DUPLICATE_OPEN_POSITION")
        ):
            counts["trial_occupied"] += 1
        if l or r:

            def value(s):
                return s["trade"]["net"] if s and s["trade"] else 0

            m, n = value(x), value(y)
            pairs.append(
                {
                    "at": k[0],
                    "strategy": k[1],
                    "direction": k[2],
                    "group": group,
                    "current": x["id"] if x else None,
                    "trial": y["id"] if y else None,
                    "difference": round(n - m, 2) if None not in (m, n) else None,
                    "current_reason": x.get("code") if x else "NO_SIGNAL",
                    "trial_reason": y.get("code") if y else "NO_SIGNAL",
                }
            )
    return {
        "counts": dict(counts),
        "pairs": pairs,
        "attribution": {
            g: round(sum(p["difference"] or 0 for p in pairs if p["group"] == g), 2)
            for g in ("both", "current_only", "trial_only")
        },
    }


def missed(rows):
    groups = defaultdict(list)
    for x in rows:
        if x["status"] == "SKIPPED":
            groups[x["strategy"], x["code"] or "UNCLASSIFIED"].append(x.get("shadow_r"))
    return [
        {
            "strategy": s,
            "code": code,
            "skipped": len(xs),
            "evaluated": sum(x is not None for x in xs),
            "positive": sum(x is not None and x > 0 for x in xs),
            "mean_r": avg(xs),
        }
        for (s, code), xs in groups.items()
    ]


def alerts(rows, now, limit=2400):
    issues = []
    week = now.date() - timedelta(days=now.weekday())
    this_week = [x for x in rows if local(x["entry"]).date() >= week]
    if metrics(this_week)["drawdown"] >= limit:
        issues.append("Weekly closed-trade drawdown reached one daily loss budget")
    opens = [x for x in rows if x["open"]]
    if len(opens) > 1:
        issues.append("Multiple open positions")
    seen = set()
    for x in rows:
        ref = x["id"]
        if x["signal"] in seen:
            issues.append(f"{ref} duplicate signal link")
        seen.add(x["signal"])
        if x["open"]:
            if not x["stop"] or x["stop"] <= 0:
                issues.append(f"{ref} missing stop")
            if (
                local(x["entry"]).date() < now.date()
                or now.strftime("%H:%M") >= "15:15"
            ):
                issues.append(f"{ref} still open after square-off")
        elif (
            x["net"] is None
            or x["exit"] is None
            or None in (x["gross"], x["brokerage"], x["tax"])
            or abs(x["gross"] - x["brokerage"] - x["tax"] - x["net"]) > 0.015
        ):
            issues.append(f"{ref} P&L reconciliation failed")
        if max(x.get("entry_slip") or 0, x.get("exit_slip") or 0) > P.max_slippage_pct:
            issues.append(f"{ref} adverse slippage over {P.max_slippage_pct}%")
    return issues


def scenario(c, spot, expiry, at, qty, move):
    """Research only. Symmetric 30-minute moves, constant IV, zero rates, no probabilities inferred."""
    strike, px, spread = c.get("strike"), c.get("ltp"), c.get("spread_pct")
    if (
        not all([strike, px, spot, expiry, qty, move])
        or spread is None
        or spread < 0
        or px <= 0
        or move >= spot
    ):
        return None
    call = c["option_type"] == "CE"
    iv, delta = option_greeks(px, spot, strike, expiry, at, call)
    if not iv or not delta:
        return None
    years = (
        datetime.combine(expiry, datetime.min.time(), IST).replace(hour=15, minute=30)
        - at
    ).total_seconds() / 31536000
    later = years - 1800 / 31536000
    if later <= 0:
        return None
    vol = iv / 100
    d1 = (math.log(spot / strike) + vol**2 * years / 2) / (vol * math.sqrt(years))
    gamma = (
        math.exp(-d1 * d1 / 2) / math.sqrt(2 * math.pi) / spot / vol / math.sqrt(years)
    )
    fee = 2 * fills.brokerage(1, P)
    buy = fills.ceil_tick(px * (1 + spread / 200) * (1 + P.quote_slippage_pct / 100))

    def net(sign):
        mid = _bs_price(
            spot + sign * move * (1 if call else -1), strike, later, vol, call
        )
        sell = max(
            0,
            fills.floor_tick(
                mid * (1 - spread / 200) * (1 - P.quote_slippage_pct / 100)
            ),
        )
        return round(
            (sell - buy) * qty
            - fee
            - fills.statutory_charges(buy * qty, sell * qty, fee, P),
            2,
        )

    up, down = net(1), net(-1)
    return {
        "strike": strike,
        "kind": c["option_type"],
        "delta": delta,
        "gamma": round(gamma, 6),
        "decay": round((_bs_price(spot, strike, later, vol, call) - px) * qty, 2),
        "spread": spread,
        "oi": c.get("oi"),
        "volume": c.get("volume"),
        "move": round(move, 2),
        "up": up,
        "down": down,
        "even_pct": round(-down / (up - down) * 100, 1) if up > 0 > down else None,
    }
