"""Monitor each required feed independently, including a completely silent open."""
import time
from datetime import datetime

from app.services.market_data.admission import rejection
from app.services.market_data.timestamps import IST
from app.services.market_data.prev_session import SESSION_OPEN, SESSION_CLOSE


class FeedGuard:
    def __init__(self):
        self.restarts = []
        self.recoveries = 0
        self.active_date = self.silent_retry = self.session_date = None
        self.expected = {}
        self.watermarks = {}
        self.rejections = {}
        self.outages = {}
        self.recent = []
        self.last_valid = {}
        self.renewed = {}
        self.generation = 0
        self.last_close_s = self.last_reason = None
        self.last_binary = self.last_frame = self.last_ping = self.last_pong = None
        self.reset()

    def connected(self):
        self.generation += 1
        self.last_binary = self.last_frame = self.last_ping = self.last_pong = None
        self.reset()
        # A successful handshake alone doesn't prove resumed delivery.
        local = datetime.now(IST)
        if self.in_session(local):
            self.stale = bool(self.expected)

    def frame(self, message):
        # Arrival is independent of clock admission. A pong isn't market data.
        self.last_frame = time.monotonic()
        if isinstance(message, bytes):
            self.last_binary = self.last_frame
        elif message == "pong":
            self.last_pong = self.last_frame

    def configure(self, anchors):
        self.expected = {str(t): (name, exchange) for t, name, exchange in anchors}
        self.watermarks.clear()
        self.last_valid.clear()
        self.renewed.clear()
        self.rejections.clear()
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
        previous, exchange = self.watermarks.get(key, (None, 0))
        reason = rejection(local, tick.exchange_ts, tick.ltp, previous, exchange)
        if reason:
            self.rejections[reason] = self.rejections.get(reason, 0) + 1
            if reason == "future":
                self.future[key] = time.monotonic()
            return
        self.watermarks[key] = local, tick.exchange_ts
        if lag >= 86400000:
            return
        self.active_date = local.date()
        if lag <= 5000:
            now = time.monotonic()
            self.good[key] = now
            self.last_valid[key] = local
            self.future.pop(key, None)
            if spot:
                self.last_good = now
            if key in self.outages:
                self._finish(key, local, "restored")
            self.stale = bool(self.outages or self.expected.keys() - self.good.keys())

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
        # Fast recovery only after a valid spot on this connection. Retain
        # individual stream thresholds and the existing reconnect budget.
        silence = (now - self.last_binary if self.last_binary is not None
                   and self.last_good is not None else 0)
        retry = silence >= 5
        for key in keys:
            age = now - self.good.get(key, self.started)
            self.ages[key] = round(age, 2)
            # Futures trade less frequently than cash index updates.
            warn, limit = (10, 20) if self.expected.get(key, ("", "NSE"))[1] == "NSE" else (30, 60)
            if age >= warn or (silence >= 3 and age >= 3):
                last = self.last_valid.get(key)
                self.outages.setdefault(key, last if last and last.date() == local.date() else local)
            if age >= limit and now - self.future.get(key, -100) > 5:
                retry = True
        self.stale = bool(self.outages or self.expected.keys() - self.good.keys())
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
        self.last_reason = "binary_silence" if silence >= 5 else "required_stream"
        self.recoveries += 1
        self.recycling = True
        return True

    def renewal(self):
        """Retry one quiet anchor while other streams are delivering. No health reset."""
        now = time.monotonic()
        if (self.recycling or not self.in_session(datetime.now(IST))
                or not any(now - t < 3 for t in self.good.values())):
            return None
        for key in self.outages:
            if (key in self.expected and self.ages.get(key, 0) >= 10
                    and now - self.future.get(key, -100) > 5
                    and now - self.renewed.get(key, -100) >= 60):
                self.renewed[key] = now
                return self.expected[key][1], key
        return None

    def status(self):
        now = time.monotonic()
        def elapsed(stamp):
            return None if stamp is None else round(now - stamp, 3)

        age = None if self.last_good is None else round(time.monotonic() - self.last_good, 2)
        return dict(stale=self.stale, last_spot_lag_ms=self.lag_ms,
                    rejected=dict(self.rejections),
                    generation=self.generation, last_reconnect_reason=self.last_reason,
                    last_close_s=self.last_close_s, frame_age_s=elapsed(self.last_frame),
                    binary_age_s=elapsed(self.last_binary), ping_age_s=elapsed(self.last_ping),
                    pong_age_s=elapsed(self.last_pong),
                    awaiting_streams=sorted(self.expected.keys() - self.good.keys()),
                    seconds_since_good_spot=age, reconnect_requests=self.recoveries,
                    streams={t: dict(symbol=name, age_s=self.ages.get(t), lag_ms=self.lags.get(t),
                                     last_renewal_age_s=elapsed(self.renewed.get(t)),
                                     stale_since=self.outages[t].isoformat() if t in self.outages else None)
                             for t, (name, _) in self.expected.items()},
                    outages=self.recent)
