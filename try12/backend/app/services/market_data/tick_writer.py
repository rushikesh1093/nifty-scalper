"""
Tick writer — buffers incoming ticks in memory and batch-inserts to PostgreSQL.
Uses an asyncio queue to decouple the WebSocket receive loop from DB writes.
Also builds rolling 1-minute OHLC candles in memory.
"""
import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.base import AsyncSessionLocal
from app.db.models.tick import Tick
from app.db.models.ohlc import OHLC
from app.core.config import settings
from app.services.market_data.candle_quality import MinuteQuality, candle_rejected
from app.services.market_data.feed import TickData
from app.services.market_data.prev_session import SESSION_CLOSE, SESSION_OPEN
from app.services.market_data.timestamps import IST
from app.services.cache.redis_client import redis_cache

logger = logging.getLogger(__name__)

BATCH_SIZE     = 200   # Insert ticks when queue hits this size
FLUSH_INTERVAL = 1.0   # Or flush every 1 second, whichever comes first
CANDLE_INTERVAL = 60   # 1-minute candles (seconds)


def batch_delay(tick):
    # Leave time for commit and cache publication ahead of the :02 decision.
    # Never synthesize a close before the first valid tick in a new minute.
    return min(FLUSH_INTERVAL, 0.1) if tick.received_at.second < 2 else FLUSH_INTERVAL


class CandleBuilder:
    """
    In-memory rolling 1-minute OHLC candle builder per token.
    Emits a completed candle dict when the minute rolls over.

    Volume: the feed's ``volume`` is the day's CUMULATIVE traded volume, so a
    candle's volume is the cumulative at its last tick minus the cumulative at
    the previous candle's last tick — per-minute volume, the same meaning as
    the broker's historical candles that seed Redis. The first candle after a
    start counts from its own first tick.
    """
    def __init__(self):
        # token → {open, high, low, close, volume, oi, bucket_start, _base, _cum}
        self._candles: dict[str, dict] = {}
        self._latest = {}
        self._exchange = {}
        self.rejected = 0

    def update(self, tick: TickData) -> Optional[dict]:
        """
        Process a tick. Returns a completed candle dict if the minute flipped,
        otherwise None.
        """
        # received_at is aware UTC (TickData); astimezone keeps the instant even
        # if a non-UTC aware value slips through, instead of relabelling it.
        now = tick.received_at.astimezone(timezone.utc).replace(second=0, microsecond=0)
        token = tick.token
        previous = self._latest.get(token)
        if candle_rejected(tick.received_at, tick.exchange_ts, tick.ltp, tick.volume,
                           previous, self._exchange.get(token, 0), now):
            self.rejected += 1
            return None
        self._latest[token] = tick.received_at
        if tick.exchange_ts:
            self._exchange[token] = tick.exchange_ts
        completed = None

        if token in self._candles:
            c = self._candles[token]
            if now > c["bucket_start"]:
                # Minute rolled — emit completed candle
                completed = self._finish(c)
                completed["quality"] = c["_quality"].finish(tick.received_at)
                # A cumulative delta across a delivery hole is not one minute's volume.
                # Use the same baseline as a mid-session startup after a gap.
                adjacent = (now - c["bucket_start"]).total_seconds() == CANDLE_INTERVAL
                base = c["_cum"] if adjacent else None
                self._candles[token] = self._new_candle(tick, now, base=base)
            else:
                # Update running candle
                c["_quality"].add(tick.received_at, tick.exchange_ts)
                c["high"]   = max(c["high"],  tick.ltp)
                c["low"]    = min(c["low"],   tick.ltp)
                c["close"]  = tick.ltp
                if tick.volume:
                    c["_cum"] = tick.volume
                c["oi"]     = tick.oi or c["oi"]
        else:
            self._candles[token] = self._new_candle(tick, now)

        if "_quality" not in self._candles[token]:
            self._candles[token]["_quality"] = MinuteQuality(now, tick.received_at, previous, tick.exchange_ts)
        return completed

    @staticmethod
    def _finish(c: dict) -> dict:
        """The emitted candle: per-minute volume, no builder-internal keys."""
        out = {k: v for k, v in c.items() if not k.startswith("_")}
        base, cum = c["_base"], c["_cum"]
        if cum < base:          # cumulative restarted (new session): count from zero
            base = 0
        out["volume"] = max(0, cum - base)
        return out

    def _new_candle(self, tick: TickData, bucket: datetime,
                    base: Optional[int] = None) -> dict:
        # Store bucket_start in IST so strategy time-window checks work correctly.
        # bucket is already UTC with tzinfo; convert to IST (UTC+5:30).
        ist_bucket = bucket.astimezone(IST)
        cum = tick.volume or 0
        if base is None:        # first candle for this token: count from its first tick
            base = cum
        elif cum and cum < base:
            base = 0            # cumulative restarted (new session)
        return {
            "_base":        base,
            "_cum":         max(cum, base) if cum else base,
            "token":        tick.token,
            "exchange":     tick.exchange,
            "interval":     "ONE_MINUTE",
            "timestamp":    ist_bucket.isoformat(),   # IST ISO string for strategy use
            "open":         tick.ltp,
            "high":         tick.ltp,
            "low":          tick.ltp,
            "close":        tick.ltp,
            "volume":       tick.volume or 0,
            "oi":           tick.oi or 0,
            "bucket_start": bucket,                   # UTC datetime for DB write
        }


class TickWriter:
    """
    Async tick writer with:
      - In-memory queue
      - Batch DB insert
      - 1-minute candle aggregation → OHLC table
    """

    def __init__(self):
        self._queue: asyncio.Queue[TickData] = asyncio.Queue(maxsize=10_000)
        self._candle_builder = CandleBuilder()
        self._spot_gaps = {}
        self._gap_day = None
        self._running = False
        self._pending = []
        self.failures = self.dropped = self.cache_errors = 0
        self.commit_uncertain = False
        self._task: Optional[asyncio.Task] = None
        # Symbol lookup: token → symbol (populated lazily from ticks)
        self._token_symbol: dict[str, str] = {}

    async def start(self):
        if self.commit_uncertain:
            raise RuntimeError("Reconcile uncertain commit before restarting writer")
        if self._task and not self._task.done():
            return
        self._running = True
        self._task = asyncio.create_task(self._worker())
        logger.info("TickWriter started.")

    async def stop(self):
        self._running = False
        if self._task:
            await self._task
        # Flush remaining ticks
        await self._flush()
        logger.info("TickWriter stopped.")

    async def push(self, tick: TickData):
        """Called by MarketFeed handler for every incoming tick."""
        try:
            self._queue.put_nowait(tick)
        except asyncio.QueueFull:
            self.dropped += 1
            logger.warning("TickWriter queue full — dropping tick for token %s", tick.token)

    async def _worker(self):
        """Main drain loop: collect ticks and flush in batches."""
        while self._running or not self._queue.empty():
            if not self._pending:
                try:
                    self._pending.append(await asyncio.wait_for(self._queue.get(), FLUSH_INTERVAL))
                except asyncio.TimeoutError:
                    continue
                deadline = asyncio.get_running_loop().time() + batch_delay(self._pending[0])
                while self._running and len(self._pending) < BATCH_SIZE:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    try:
                        incoming = await asyncio.wait_for(self._queue.get(), remaining)
                        self._pending.append(incoming)
                        if incoming.received_at.second < 2:
                            deadline = min(deadline, asyncio.get_running_loop().time() + batch_delay(incoming))
                    except asyncio.TimeoutError:
                        break
            await self._persist_pending()
        await self._flush()

    async def _persist_pending(self):
        while self._pending:
            try:
                await self._flush_buffer(list(self._pending))
            except Exception:
                self.failures += 1
                if self.commit_uncertain or not self._running:
                    raise
                logger.exception("Retrying uncommitted tick batch")
                await asyncio.sleep(1)
            else:
                self._pending.clear()

    async def _flush_buffer(self, ticks: list[TickData]):
        # Stage only touched buckets. Failed transactions cannot advance aggregation.
        import copy
        builder = copy.copy(self._candle_builder)
        builder._candles = dict(builder._candles)
        builder._latest = dict(builder._latest)
        builder._exchange = dict(builder._exchange)
        for token in {t.token for t in ticks}:
            if token in builder._candles:
                builder._candles[token] = dict(builder._candles[token])
                builder._candles[token]["_quality"] = copy.copy(builder._candles[token]["_quality"])
        publish = []
        tick_rows   = []
        candle_rows = []

        for tick in ticks:
            tick_rows.append({
                "token":        tick.token,
                "symbol":       self._token_symbol.get(tick.token, tick.token),
                "exchange":     tick.exchange,
                "ltp":          tick.ltp,
                "open":         tick.open   or None,
                "high":         tick.high   or None,
                "low":          tick.low    or None,
                "close":        tick.close  or None,
                "volume":       tick.volume or None,
                "oi":           tick.oi     or None,
                "best_bid":     tick.best_bid     or None,
                "best_ask":     tick.best_ask     or None,
                "best_bid_qty": tick.best_bid_qty or None,
                "best_ask_qty": tick.best_ask_qty or None,
                "exchange_ts":  tick.exchange_ts  or None,
                "timestamp":    tick.received_at,
            })

            completed = builder.update(tick)
            if completed:
                # Keep raw ticks, but a weekend or pre-open quote must not evict
                # indicator history. Check the bucket being closed, not the new
                # tick, so a 15:30 tick still commits the 15:29 candle.
                bucket = completed["bucket_start"].astimezone(IST)
                if bucket.weekday() >= 5 or not SESSION_OPEN <= bucket.time() < SESSION_CLOSE:
                    continue
                # Push to Redis so strategy_runner can read candles in real-time
                redis_candle = {
                    "token":     completed["token"],
                    "symbol":    self._token_symbol.get(completed["token"], completed["token"]),
                    "interval":  completed["interval"],
                    "timestamp": completed["timestamp"],
                    "open":      completed["open"],
                    "high":      completed["high"],
                    "low":       completed["low"],
                    "close":     completed["close"],
                    "volume":    completed["volume"],
                    "oi":        completed["oi"],
                    "quality":   completed["quality"],
                }
                publish.append(redis_candle)

                candle_rows.append({
                    "token":     completed["token"],
                    "symbol":    self._token_symbol.get(completed["token"], completed["token"]),
                    "exchange":  completed["exchange"],
                    "interval":  completed["interval"],
                    "open":      completed["open"],
                    "high":      completed["high"],
                    "low":       completed["low"],
                    "close":     completed["close"],
                    "volume":    completed["volume"],
                    "oi":        completed["oi"],
                    "timestamp": completed["bucket_start"],
                })

        async with AsyncSessionLocal() as db:
            try:
                if tick_rows:
                    await db.execute(pg_insert(Tick).values(tick_rows))

                if candle_rows:
                    stmt = pg_insert(OHLC).values(candle_rows)
                    stmt = stmt.on_conflict_do_update(
                        constraint="uq_ohlc_token_interval_ts",
                        set_={
                            "open":   stmt.excluded.open,
                            "high":   stmt.excluded.high,
                            "low":    stmt.excluded.low,
                            "close":  stmt.excluded.close,
                            "volume": stmt.excluded.volume,
                            "oi":     stmt.excluded.oi,
                        },
                    )
                    await db.execute(stmt)

                self.commit_uncertain = True
                await db.commit()
                logger.debug(
                    "Flushed %d ticks, %d candles to DB",
                    len(tick_rows), len(candle_rows)
                )
            except Exception as exc:
                await db.rollback()
                logger.error("DB flush error: %s", exc, exc_info=True)
                raise
        self.commit_uncertain = False
        self._candle_builder = builder
        for candle in publish:
            self._record_quality(candle)
            try:
                await redis_cache.push_candle(candle["token"], "ONE_MINUTE", candle)
            except Exception:
                self.cache_errors += 1
                logger.exception("Committed candle missing from cache")

    async def _flush(self):
        """Final flush on shutdown."""
        await self._persist_pending()
        while not self._queue.empty():
            while not self._queue.empty() and len(self._pending) < BATCH_SIZE:
                self._pending.append(self._queue.get_nowait())
            await self._persist_pending()

    def _record_quality(self, candle):
        token, stamp = candle["token"], candle["timestamp"]
        if token not in (settings.NIFTY_TOKEN, settings.BANKNIFTY_TOKEN):
            return
        if self._gap_day is None or stamp[:10] > self._gap_day:
            self._spot_gaps.clear()
            self._gap_day = stamp[:10]
        if stamp[:10] == self._gap_day and candle["quality"]["incomplete"]:
            self._spot_gaps[token, stamp] = dict(token=token, minute=stamp, **candle["quality"])

    def diagnostics(self):
        return {
            "spot_gaps": list(self._spot_gaps.values()),
            "running": bool(self._task and not self._task.done()),
            "pending": len(self._pending) + self._queue.qsize(),
            "failures": self.failures,
            "dropped": self.dropped,
            "cache_errors": self.cache_errors,
            "rejected": self._candle_builder.rejected,
            "commit_uncertain": self.commit_uncertain,
        }

    def register_symbol(self, token: str, symbol: str):
        """Register token→symbol mapping so ticks carry symbol name."""
        self._token_symbol[token] = symbol


# App-level singleton
tick_writer = TickWriter()
