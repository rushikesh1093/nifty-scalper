"""Delivery diagnostics only. No signals, orders or changes to existing bars."""
import math
from datetime import datetime, timedelta

from app.core.trading_params import TradingParams
from app.services.market_data.timestamps import IST
from app.services.market_data.prev_session import SESSION_OPEN, SESSION_CLOSE
from app.services.trading.fills import tick_age_seconds

STALE_SECONDS = TradingParams().stale_tick_seconds


def fresh_quote(row, now):
    if not isinstance(row, dict):
        return False
    try:
        age = tick_age_seconds(row, now)
        bid, ask = float(row["best_bid"]), float(row["best_ask"])
        return (age is not None and 0 <= age <= STALE_SECONDS
                and 0 < bid <= ask and math.isfinite(ask))
    except (TypeError, KeyError, ValueError, OverflowError):
        return False


def blocks_live_feed(recovery):
    """Only a known comparison-only HTTP error may be isolated from live health."""
    return any(v.get("error") and (
        v["error"] != "HTTPStatusError" or v.get("missing") != 0
        or v.get("comparison_only") is not True
        or v.get("http_status") not in (408, 429, 500, 502, 503, 504)
    ) for v in recovery.values())


class DeliveryAudit:
    def __init__(self):
        self.failed_since = {}
        self.sent_at = {}
        self.retries = 0
        self.vix = {}
        self.vix_sent = None
        self.quotes = {}
        self.suspect = {}
        self.options = {}
        self.checked = {}
        self.broad_since = None

    def observe(self, token, previous, current):
        # A delivery interruption can damage both boundary bars even if neither
        # is absent. Queue those minutes for a read-only broker comparison.
        if (current - previous).total_seconds() < 10:
            return
        left, right = previous.astimezone(IST), current.astimezone(IST)
        if left.date() != right.date() or left.weekday() >= 5:
            return
        for stamp in (left, right):
            if SESSION_OPEN <= stamp.time() < SESSION_CLOSE:
                self.suspect.setdefault(token, set()).add(stamp.replace(second=0, microsecond=0))

    async def check_vix(self, token, cache, feed, now=None):
        """Refresh the index subscription before expiry. Never manufacture a tick."""
        tick = await cache.get_tick(token)
        now = now or datetime.now(IST)
        if now.weekday() >= 5 or not SESSION_OPEN <= now.time() < SESSION_CLOSE:
            return
        try:
            age = tick_age_seconds(tick, now)
            price = float((tick or {}).get("ltp") or 0)
        except (AttributeError, ValueError, TypeError, OverflowError):
            age, price = None, 0
        valid = age is not None and math.isfinite(price) and price > 0
        self.vix = dict(at=now.isoformat(), age_s=age, fresh=valid and age <= STALE_SECONDS)
        if valid and age < max(1, STALE_SECONDS - 20):
            return
        if feed.guard.stale or (self.vix_sent and now - self.vix_sent < timedelta(seconds=60)):
            return
        await feed.send_subscribe("NSE", [token])
        self.vix_sent = now
        self.vix["resent"] = True

    async def check_quotes(self, tokens, cache, feed, now=None):
        fixed = now
        now = fixed or datetime.now(IST)
        if not tokens or not SESSION_OPEN <= now.time() < SESSION_CLOSE or now.weekday() >= 5:
            self.failed_since.clear()
            self.broad_since = None
            self.quotes = {}
            return
        values = await cache.get_multiple_ticks(sorted(tokens))
        # MGET may return ticks newer than the time the request was issued.
        now = fixed or datetime.now(IST)
        if now.time() >= SESSION_CLOSE:
            return
        missing = {t for t in tokens if not fresh_quote(values.get(t), now)}
        # A valid book approaching expiry can be renewed before the first
        # stale sample. Spreads never count as delivery failures.
        aging = {t for t in set(tokens) - missing
                 if tick_age_seconds(values[t], now) >= max(1, STALE_SECONDS - 20)}
        self.failed_since = {t: self.failed_since.get(t, now) for t in missing}
        due = sorted(t for t in missing | aging
                     if (t in aging or now - self.failed_since[t] >= timedelta(seconds=30))
                     and (t not in self.sent_at or now - self.sent_at[t] >= timedelta(minutes=3)))
        self.quotes = dict(at=now.isoformat(), expected=len(tokens), fresh=len(tokens)-len(missing),
                           missing=sorted(missing), retries=self.retries)
        # A broad outage belongs to the feed watchdog. Avoid a resend storm.
        broad = len(missing) > max(10, len(tokens) // 2)
        self.broad_since = (self.broad_since or now) if broad else None
        if feed.guard.stale or (broad and now - self.broad_since < timedelta(seconds=90)):
            self.quotes["suppressed"] = True
            return
        if due:
            # If only options went silent, recover in small, fair batches.
            due.sort(key=lambda t: self.sent_at.get(t, self.failed_since.get(t, now)))
            batch = due[:25]
            await feed.send_subscribe("NFO", batch)
            self.sent_at.update(dict.fromkeys(batch, now))
            self.retries += len(batch)
            self.quotes.update(retries=self.retries, resent=batch)

    def status(self):
        return dict(vix=self.vix, quotes=self.quotes, options=self.options,
                    pending_checks=sum(len(v) for v in self.suspect.values()))
