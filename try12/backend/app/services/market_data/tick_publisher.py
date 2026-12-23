"""Ordered delivery off the socket reader. Raw ticks use the independent DB queue."""
import asyncio
import logging
import time

logger = logging.getLogger(__name__)


class TickPublisher:
    def __init__(self, cache, capacity=2048):
        self.cache = cache
        self.queue = asyncio.Queue(maxsize=capacity)
        self.failed = self.skipped = self.batches = 0
        self.degraded = False
        self.last_wait_ms = self.last_write_ms = 0
        self.task = None

    def submit(self, tick):
        # Prefer recent prices under pressure. Stored tick evidence is unaffected.
        if self.queue.full():
            self.queue.get_nowait()
            self.queue.task_done()
            self.skipped += 1
            self.degraded = True
        self.queue.put_nowait((time.monotonic(), tick))

    async def run(self):
        while True:
            group = [await self.queue.get()]
            try:
                # Drain immediately available updates without a per-tick network wait.
                while len(group) < 128 and not self.queue.empty():
                    group.append(self.queue.get_nowait())
                start = time.monotonic()
                self.last_wait_ms = round(1000 * (start - group[0][0]), 2)
                fresh = [row for queued, row in group if start - queued <= 1.0]
                self.skipped += len(group) - len(fresh)
                if not fresh:
                    self.degraded = True
                if fresh:
                    try:
                        await asyncio.wait_for(self.cache.publish_batch(fresh), timeout=1.0)
                        self.batches += 1
                        self.degraded = len(group) != len(fresh)
                    except Exception as exc:
                        self.failed += len(fresh)
                        self.degraded = True
                        logger.warning("Snapshot batch unavailable (%s)", type(exc).__name__)
                    self.last_write_ms = round(1000 * (time.monotonic() - start), 2)
            finally:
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
        return dict(running=bool(self.task and not self.task.done()), pending=self.queue.qsize(),
                    degraded=self.degraded, batches=self.batches, failed=self.failed, skipped=self.skipped,
                    last_wait_ms=self.last_wait_ms, last_write_ms=self.last_write_ms)
