"""Receipt-time evidence for observed candles. Silence need not mean a feed outage."""
from datetime import timedelta

from app.services.market_data.timestamps import IST
from app.services.market_data.prev_session import SESSION_OPEN, SESSION_CLOSE
from app.services.market_data.admission import rejection

GAP_SECONDS = 10
MINUTE = timedelta(minutes=1)


def candle_rejected(received, exchange_ms, price, volume, previous, watermark, bucket):
    return (rejection(received, exchange_ms, price, previous, watermark)
            or (volume or 0) < 0
            or (exchange_ms and exchange_ms < bucket.timestamp() * 1000))


class MinuteQuality:
    """One token/minute. Only immutable fields so staged writer copies are safe."""
    def __init__(self, bucket, received, previous, exchange=None):
        self.first_ms = self.last_ms = exchange or None
        self.bucket = bucket
        self.first = self.last = received
        self.count = 1
        self.longest = 0.
        self.span = None
        self.gaps = 0
        self._observe(self._boundary(previous, bucket), received)

    def _boundary(self, receipt, fallback):
        if receipt is not None:
            local = receipt.astimezone(IST)
            if (local.date() == self.bucket.astimezone(IST).date()
                    and SESSION_OPEN <= local.time() < SESSION_CLOSE):
                return receipt
        return fallback

    def _observe(self, left, right):
        if right <= self.bucket or left >= self.bucket + MINUTE:
            return
        seconds = (right - left).total_seconds()
        if seconds >= GAP_SECONDS:
            self.gaps += 1
            if seconds > self.longest:
                self.span = (left, right)
        if seconds > self.longest:
            self.longest = seconds

    def add(self, received, exchange=None):
        self.last_ms = exchange or None
        self._observe(self.last, received)
        self.last = received
        self.count += 1

    def finish(self, following):
        self._observe(self.last, self._boundary(following, self.bucket + MINUTE))
        def stamp(t):
            return t.astimezone(IST).isoformat()
        result = dict(incomplete=bool(self.gaps), accepted_ticks=self.count,
                      first=stamp(self.first), last=stamp(self.last),
                      first_exchange_ms=self.first_ms, last_exchange_ms=self.last_ms,
                      closed_on_receipt=following.isoformat() if following else None,
                      max_gap_s=self.longest, gap_count=self.gaps)
        if self.span:
            left, right = self.span
            result.update(gap_start=stamp(left), gap_end=stamp(right),
                          overlap_s=(min(right, self.bucket + MINUTE) - max(left, self.bucket)).total_seconds())
        return result


class MinuteScan:
    """One historical token in writer order. Only for retrospective reports."""
    def __init__(self):
        self.previous = self.current = None
        self.watermark = 0
        self.minutes = {}

    def add(self, receipt, exchange, price, volume):
        bucket = receipt.replace(second=0, microsecond=0)
        if candle_rejected(receipt, exchange, price, volume, self.previous, self.watermark, bucket):
            return
        if self.current is None or bucket != self.current.bucket:
            if self.current:
                self.minutes[self.current.bucket] = self.current.finish(receipt)
            self.current = MinuteQuality(bucket, receipt, self.previous, exchange)
        else:
            self.current.add(receipt, exchange)
        self.previous, self.watermark = receipt, exchange or self.watermark

    def finish(self):
        if self.current:
            self.minutes[self.current.bucket] = self.current.finish(None)
            self.current = None
        return self.minutes


def afternoon_gaps(source, minutes):
    """The morning range, six prior five-minute bars and the breakout bar."""
    end = source.astimezone(IST).replace(second=0, microsecond=0) + MINUTE
    opening = end.replace(hour=9, minute=15)
    result = []
    for stamp in sorted(minutes):
        if opening <= stamp < opening + 135 * MINUTE:
            part = "morning_range"
        elif end - 35 * MINUTE <= stamp < end - 5 * MINUTE:
            part = "consolidation"
        elif end - 5 * MINUTE <= stamp < end:
            part = "breakout"
        else:
            continue
        result.append(dict(minute=stamp.astimezone(IST).isoformat(), window=part))
    return result
