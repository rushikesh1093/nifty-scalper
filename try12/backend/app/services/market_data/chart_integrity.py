"""Bounded, read-only inspection of the actual Redis values, independent of seed counters."""
import asyncio
import json
from collections import Counter
from datetime import datetime, timedelta

from app.services.market_data.timestamps import IST, try_normalize_candle_timestamp
from app.services.market_data.prev_session import SESSION_OPEN, SESSION_CLOSE


def audit(token, symbol, expiry, end, raw, ttl):
    from app.services.market_data.market_manager import _valid_bar
    start = datetime.combine(end.date(), SESSION_OPEN, IST)
    minute = timedelta(minutes=1)
    expected = {start + i * minute for i in range((end-start)//minute + 1)}
    seen, issues, previous = set(), Counter(), None
    if not expiry or expiry < end.date():
        issues["contract_expiry"] += 1
    for item in raw:
        try:
            bar = json.loads(item)
            stamp = try_normalize_candle_timestamp(bar.get("timestamp"))
            if stamp is None or stamp.second or stamp.microsecond:
                raise ValueError()
            if (str(bar.get("token")) != token or bar.get("symbol") != symbol
                    or bar.get("interval") != "ONE_MINUTE"):
                issues["contract"] += 1
                continue
            if previous and previous >= stamp:
                issues["unordered_or_duplicate"] += 1
            previous = stamp
            if stamp > end or not SESSION_OPEN <= stamp.time() < SESSION_CLOSE:
                issues["unexpected_time"] += 1
            if stamp not in expected:
                continue
            if not _valid_bar(bar):
                issues["invalid"] += 1
            elif (bar.get("quality") or {}).get("incomplete"):
                issues["incomplete"] += 1
            else:
                seen.add(stamp)
        except (AttributeError, ValueError, TypeError, OverflowError):
            issues["malformed"] += 1
    missing = sorted(expected - seen)
    state = ("empty" if not raw else "invalid_ttl" if ttl <= 0 else
             "stale" if end not in seen else "partial" if missing or issues else "complete")
    return dict(state=state, ttl_s=ttl, expected=len(expected), valid=len(seen),
                last_valid=max(seen).isoformat() if seen else None,
                missing=len(missing), missing_minutes=[t.strftime("%H:%M") for t in missing],
                issues=dict(issues))


async def inspect_key(cache, token, symbol, expiry, end):
    key = f"ohlc:{token}:ONE_MINUTE"
    try:
        async with cache._r().pipeline(transaction=True) as pipe:
            pipe.lrange(key, -500, -1)
            pipe.ttl(key)
            raw, ttl = await asyncio.wait_for(pipe.execute(), 1)
        detail = audit(token, symbol, expiry, end, raw, ttl)
    except Exception as exc:
        detail = dict(state="unavailable", error=type(exc).__name__)
    return dict(key=key, symbol=symbol, expiry=expiry, **detail)


async def inspect_page(manager, cache, offset, limit, now):
    from app.services.market_data.market_manager import _chart_end
    end = _chart_end(now, manager._broker_closes)
    watch = sorted(manager._watch_symbols.items())
    results = []
    for token, symbol in watch[offset:offset + limit]:
        expiry = manager._watch_expiry.get(token)
        results.append(await inspect_key(cache, token, symbol, expiry, end))
    return dict(as_of=now.isoformat(), expected_end=end.isoformat(), total=len(watch),
                offset=offset, page_counts=dict(Counter(row["state"] for row in results)),
                charts=results)
