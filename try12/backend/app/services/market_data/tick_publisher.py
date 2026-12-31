"""Ordered delivery off the socket reader. Raw ticks use the independent DB queue."""
import asyncio
import logging
import time

logger = logging.getLogger(__name__)


class TickPublisher:
    # Room for a recovery burst (2,307 ticks plus 1,021 in the next second).
    # Queue age still limits publication when Redis cannot catch up.
    BATCH_SIZE = 128
    YIELD_EVERY = 32

    def __init__(self, cache, capacity=4096):
        self.cache = cache
        self.queue = asyncio.Queue(maxsize=capacity)
        self.failed = self.skipped = self.batches = 0
        self.degraded = False
        self.peak_pending = self.overload_events = 0
        self.last_overload = None
        self.overflow = self.expired = 0
        self.started_write = None
        self.last_wait_ms = self.last_write_ms = 0
        self.task = None

    def _pressure(self):
        now = time.monotonic()
        if self.last_overload is None or now - self.last_overload >= 60:
            self.overload_events += 1
            logger.warning("Quote delivery under pressure (pending=%d, skipped=%d, failed=%d)",
                           self.queue.qsize(), self.skipped, self.failed)
        self.last_overload = now

    def submit(self, tick):
        # Prefer recent prices under pressure. Stored tick evidence is unaffected.
        if self.queue.full():
            self.queue.get_nowait()
            self.queue.task_done()
            self.skipped += 1
            self.overflow += 1
            self._pressure()
            self.degraded = True
        self.queue.put_nowait((time.monotonic(), tick))
        self.peak_pending = max(self.peak_pending, self.queue.qsize())
        if self.queue.qsize() * 5 >= self.queue.maxsize * 4:
            self._pressure()

    async def yield_if_backlogged(self):
        """Let the ordered worker drain buffered frames without waiting for Redis."""
        pending = self.queue.qsize()
        if pending >= self.BATCH_SIZE and pending % self.YIELD_EVERY == 0:
            await asyncio.sleep(0)

    async def run(self):
        while True:
            group = [await self.queue.get()]
            try:
                # Drain immediately available updates without a per-tick network wait.
                while len(group) < self.BATCH_SIZE and not self.queue.empty():
                    group.append(self.queue.get_nowait())
                start = time.monotonic()
                self.last_wait_ms = round(1000 * (start - group[0][0]), 2)
                fresh = [row for queued, row in group if start - queued <= 1.0]
                self.skipped += len(group) - len(fresh)
                self.expired += len(group) - len(fresh)
                if len(group) != len(fresh) or self.last_wait_ms > 500:
                    self._pressure()
                if not fresh:
                    self.degraded = True
                if fresh:
                    try:
                        self.started_write = start
                        await asyncio.wait_for(self.cache.publish_batch(fresh), timeout=1.0)
                        self.batches += 1
                        self.degraded = len(group) != len(fresh)
                    except Exception as exc:
                        self.failed += len(fresh)
                        self._pressure()
                        self.degraded = True
                        logger.warning("Snapshot batch unavailable (%s)", type(exc).__name__)
                    self.last_write_ms = round(1000 * (time.monotonic() - start), 2)
                    if self.last_write_ms > 500:
                        self._pressure()
            finally:
                self.started_write = None
                for _ in group:
                    self.queue.task_done()

    def start(self):
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run())

    async def stop(self):
        if self.task is None:
            return
        try:
            await asyncio.wait_for(self.queue.join(), timeout=3)
        except asyncio.TimeoutError:
            logger.warning("Quote publisher drain timed out")
        finally:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
            while not self.queue.empty():
                self.queue.get_nowait()
                self.queue.task_done()
                self.skipped += 1

    def status(self):
        now = time.monotonic()
        pressure = self.last_overload is not None and now - self.last_overload < 60
        return dict(pressure=pressure, peak_pending=self.peak_pending,
                    capacity=self.queue.maxsize, expired=self.expired, overflow=self.overflow,
                    overload_events=self.overload_events,
                    in_flight_ms=round(1000 * (now - self.started_write)) if self.started_write else 0,
                    running=bool(self.task and not self.task.done()), pending=self.queue.qsize(),
                    degraded=self.degraded, batches=self.batches, failed=self.failed, skipped=self.skipped,
                    last_wait_ms=self.last_wait_ms, last_write_ms=self.last_write_ms)
