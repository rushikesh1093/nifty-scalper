"""Validation for Study observations only. Never used for order or entry decisions."""
import math
from datetime import datetime, time, timedelta
from enum import Enum

from app.services.market_data.timestamps import IST, try_normalize_candle_timestamp
from app.services.trading.fills import tick_age_seconds

MAX_AGE_S = 120


def number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def price(tick, token, now, *, exchange=None, name=None):
    if not tick:
        return None, "missing_tick"
    if not isinstance(tick, dict):
        return None, "invalid_tick"
    if not tick.get("token"):
        return None, "missing_token"
    if not token or str(tick["token"]) != str(token):
        return None, "wrong_token"
    if exchange and tick.get("exchange", exchange) != exchange:
        return None, "wrong_exchange"
    if exchange == "NSE" and any(tick.get(key) is not None for key in ("expiry", "option_type", "strike")):
        return None, "wrong_contract"
    if exchange == "NSE" and tick.get("instrument_type", "INDEX") != "INDEX":
        return None, "wrong_instrument_type"
    if name and tick.get("underlying", name) != name:
        return None, "wrong_underlying"
    if not tick.get("ts"):
        return None, "missing_receipt_time"
    if "exchange_ts" not in tick:
        return None, "missing_exchange_time"
    if not tick["exchange_ts"]:
        return None, "invalid_exchange_time"
    age = tick_age_seconds(tick, now)
    if age is None:
        return None, "invalid_or_future_time"
    # The feed rejects exchange times ahead of receipt, even if observation
    # happens later. Do not let an aged cache entry evade that check.
    receipt = datetime.fromisoformat(str(tick["ts"]))
    if receipt.tzinfo is None:
        return None, "ambiguous_receipt_time"
    if float(tick["exchange_ts"]) > receipt.timestamp() * 1000:
        return None, "exchange_after_receipt"
    if age > MAX_AGE_S:
        return None, "stale_tick"
    ltp = number(tick.get("ltp"))
    if not ltp or ltp < 0:
        return None, "invalid_price"
    return ltp, None


def contract_error(inst, tick, name, side, strike, expiry, now):
    if inst is None:
        return "missing_contract"
    if now >= datetime.combine(expiry, time(15, 30), IST):
        return "expired_contract"
    if not getattr(inst, "is_active", True) or not inst.token:
        return "inactive_contract"
    for key, expected in (("name", name), ("exchange", "NFO"), ("instrument_type", "OPTIDX"),
                          ("option_type", side), ("strike", strike), ("expiry", expiry)):
        actual = getattr(inst, key, expected)
        if isinstance(actual, Enum):
            actual = actual.value
        if actual != expected:
            return "wrong_" + key
    if isinstance(tick, dict):
        if "strike" in tick and number(tick["strike"]) != strike:
            return "wrong_strike"
        for key, expected in (("option_type", side), ("expiry", expiry),
                              ("symbol", getattr(inst, "symbol", None)),
                              ("instrument_type", "OPTIDX")):
            if key in tick and str(tick[key]) != str(expected):
                return "wrong_" + key
    return None


def leg_values(inst, tick, name, side, strike, expiry, now, errors):
    prefix = side.lower()
    reason = contract_error(inst, tick, name, side, strike, expiry, now)
    if not reason:
        ltp, reason = price(tick, inst.token, now, exchange="NFO", name=name)
    if reason:
        errors[prefix] = reason
        return None, None, None, None

    def count(key):
        value = number(tick.get(key))
        if value is None or not value.is_integer() or not 0 <= value < 2**63:
            errors[prefix + "_" + key] = "missing_or_invalid"
            return None
        return int(value)

    bid, ask = number(tick.get("best_bid")), number(tick.get("best_ask"))
    spread = None
    if bid and ask and 0 < bid <= ask:
        spread = round(ask - bid, 2)
    else:
        errors[prefix + "_spread"] = "missing_or_invalid_book"
    return ltp, count("oi"), count("volume"), spread


def candle_error(candles, token, now, *, same_day=False):
    if not candles:
        return "missing_candles"
    last = now.astimezone(IST).replace(second=0, microsecond=0) - timedelta(minutes=1)
    previous = None
    for bar in candles:
        if not isinstance(bar, dict) or str(bar.get("token")) != str(token):
            return "wrong_candle_token"
        if bar.get("interval", "ONE_MINUTE") != "ONE_MINUTE":
            return "wrong_interval"
        stamp = try_normalize_candle_timestamp(bar.get("timestamp"))
        if (not stamp or stamp.second or stamp.microsecond or stamp > last
                or not time(9, 15) <= stamp.time() < time(15, 30)):
            return "invalid_candle_time"
        if same_day and stamp.date() != last.date():
            return "insufficient_session_history"
        if previous and (stamp <= previous or
                (previous.date() == stamp.date() and stamp - previous != timedelta(minutes=1))):
            return "nonconsecutive_candles"
        previous = stamp
        quality = bar.get("quality") or {}
        if not isinstance(quality, dict) or quality.get("incomplete"):
            return "incomplete_candle"
        o, h, low, c = (number(bar.get(k)) for k in ("open", "high", "low", "close"))
        volume = number(bar.get("volume", 0))
        if (None in (o, h, low, c, volume) or volume < 0
                or not 0 < low <= min(o, c) <= max(o, c) <= h):
            return "invalid_candle"
    if previous != last:
        return "stale_candles"
    return None


def unavailable(feature):
    """Historical rows without explicit quality evidence stay unclassified."""
    snapshot = getattr(feature, "chain_snapshot", None)
    quality = snapshot.get("study_quality") if isinstance(snapshot, dict) else None
    reasons = quality.get("unavailable") if isinstance(quality, dict) else None
    if isinstance(reasons, dict):
        return {k: v for k, v in reasons.items() if isinstance(v, str)}
    return None
