"""Monitor each required feed independently, including a completely silent open."""
import math
import time
from datetime import datetime

from app.services.market_data.timestamps import IST
from app.services.market_data.prev_session import SESSION_OPEN, SESSION_CLOSE


class FeedGuard:
    def __init__(self):
        self.restarts = []
        self.recoveries = 0
        self.active_date = self.silent_retry = self.session_date = None
        self.expected = {}
        self.outages = {}
        self.recent = []
        self.reset()

    def configure(self, anchors):
        self.expected = {str(t): (name, exchange) for t, name, exchange in anchors}
        self.reset()

    def reset(self):
        self.started = self.last_good = self.lag_ms = None
        self.stale = bool(self.outages)
        self.recycling = False
        self.good = {}
        self.lags = {}
        self.future = {}
        self.ages = {}

    @staticmethod
    def in_session(local):
        return local.weekday() < 5 and SESSION_OPEN <= local.time() < SESSION_CLOSE

    def observe(self, tick):
        key = str(tick.token)
        if not tick.exchange_ts or (self.expected and key not in self.expected):
            return
        local = tick.received_at.astimezone(IST)
        if not self.in_session(local):
            return
        lag = local.timestamp() * 1000 - tick.exchange_ts
        self.lags[key] = round(lag)
        spot = self.expected.get(key, ("", "NSE"))[1] == "NSE"
        if spot:
            self.lag_ms = round(lag)
        if lag < 0:
            self.future[key] = time.monotonic()
            return
        if not math.isfinite(tick.ltp) or tick.ltp <= 0 or lag >= 86400000:
            return
        self.active_date = local.date()
        if lag <= 5000:
            now = time.monotonic()
            self.good[key] = now
            self.future.pop(key, None)
            if spot:
                self.last_good = now
            if key in self.outages:
                self._finish(key, local, "restored")
            self.stale = bool(self.outages)

    def _finish(self, key, local, outcome):
        start = self.outages.pop(key)
        self.recent.append(dict(token=key, start=start.isoformat(), end=local.isoformat(),
                                seconds=round(max(0, (local - start).total_seconds()), 2),
                                outcome=outcome))
        self.recent = self.recent[-100:]

    def should_recycle(self):
        local = datetime.now(IST)
        if not self.in_session(local):
            for token in list(self.outages):
                self._finish(token, local, "session ended")
            self.reset()
            return False
        if self.session_date != local.date():
            self.recent.clear()
            self.session_date = local.date()
        now = time.monotonic()
        if self.started is None:
            self.started = now
        keys = self.expected or self.good
        if not keys:
            self.stale = now - self.started >= 10
            return False
        retry = False
        for key in keys:
            age = now - self.good.get(key, self.started)
            self.ages[key] = round(age, 2)
            # Futures trade less frequently than cash index updates.
            warn, limit = (10, 20) if self.expected.get(key, ("", "NSE"))[1] == "NSE" else (30, 60)
            if age >= warn:
                self.outages.setdefault(key, local)
            if age >= limit and now - self.future.get(key, -100) > 5:
                retry = True
        self.stale = bool(self.outages)
        if not retry or self.recycling:
            return False
        silent = self.active_date != local.date()
        if silent and (not self.expected or now - self.started < 60 or self.silent_retry == local.date()):
            return False
        self.restarts = [t for t in self.restarts if now - t < 1800]
        if len(self.restarts) >= 3 or (self.restarts and now - self.restarts[-1] < 120):
            return False
        if silent:
            self.silent_retry = local.date()
        self.restarts.append(now)
        self.recoveries += 1
        self.recycling = True
        return True

    def status(self):
        age = None if self.last_good is None else round(time.monotonic() - self.last_good, 2)
        return dict(stale=self.stale, last_spot_lag_ms=self.lag_ms,
                    seconds_since_good_spot=age, reconnect_requests=self.recoveries,
                    streams={t: dict(symbol=name, age_s=self.ages.get(t), lag_ms=self.lags.get(t),
                                     stale_since=self.outages[t].isoformat() if t in self.outages else None)
                             for t, (name, _) in self.expected.items()},
                    outages=self.recent)
