"""Detect stalled market delivery independently of WebSocket transport state."""
import time
from datetime import datetime

from app.services.market_data.timestamps import IST
from app.services.market_data.prev_session import SESSION_OPEN, SESSION_CLOSE


class FeedGuard:
    def __init__(self):
        self.restarts = []
        self.recoveries = 0
        self.active_date = None
        self.reset()

    def reset(self):
        self.started = None
        self.last_good = None
        self.lag_ms = None
        self.stale = False
        self.recycling = False

    def observe(self, tick):
        if not tick.exchange_ts:
            return
        local = tick.received_at.astimezone(IST)
        if not self.in_session(local):
            return
        lag = local.timestamp() * 1000 - tick.exchange_ts
        self.lag_ms = round(lag)
        # A future timestamp is a clock diagnostic, never a usable quote.
        # Reconnecting will not correct a clock offset.
        if lag < 0:
            return
        self.active_date = local.date()
        if lag <= 5000:
            self.last_good = time.monotonic()
            self.stale = False

    @staticmethod
    def in_session(local):
        return local.weekday() < 5 and SESSION_OPEN <= local.time() < SESSION_CLOSE

    def should_recycle(self):
        local = datetime.now(IST)
        if not self.in_session(local):
            self.started = self.last_good = None
            self.stale = False
            return False
        now = time.monotonic()
        if self.started is None:
            self.started = now
        good = self.last_good
        age = now - (good if good is not None else self.started)
        self.stale = age >= 10
        # Report a silent open but never repeatedly reconnect on a holiday.
        if self.active_date != local.date() or age < 20 or self.recycling:
            return False
        self.restarts = [t for t in self.restarts if now - t < 1800]
        if len(self.restarts) >= 3 or (self.restarts and now - self.restarts[-1] < 120):
            return False
        self.restarts.append(now)
        self.recoveries += 1
        self.recycling = True
        return True

    def status(self):
        age = None if self.last_good is None else round(time.monotonic() - self.last_good, 2)
        return dict(stale=self.stale, last_spot_lag_ms=self.lag_ms,
                    seconds_since_good_spot=age, reconnect_requests=self.recoveries)
