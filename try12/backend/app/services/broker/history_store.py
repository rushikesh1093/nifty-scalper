"""Atomic, per-client historical admissions across processes sharing one Redis DB."""
import asyncio
import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from typing import NamedTuple

from redis.exceptions import WatchError

# Retain the longest normal cooldown plus the sender timeout and commit margin
# if a process disappears or loses Redis after sending an HTTP request.
IN_FLIGHT_SECONDS = 245 + 25 + 5

# Shared by the backend and the standalone research process on this host.
# Never derive this from cwd or create a missing database on the request path.
CHECKPOINT_DB = Path(__file__).resolve().parents[3] / "history-checkpoints.sqlite3"


class HistoryDeferred(RuntimeError):
    """No evidence obtained. Never interpret this as an empty candle."""


class HistoryRecoveryRequired(HistoryDeferred):
    """Redis and the durable checkpoint cannot be proved consistent."""


def _checkpoint(key, expected, replacement, *, enroll=False):
    """Durable compare-and-swap BEFORE Redis EXEC. An ambiguous write blocks
    admission until the exact checkpoint is visible again. No rollback on error.
    """
    uri = CHECKPOINT_DB.as_uri() + ("?mode=rwc" if enroll else "?mode=rw")
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=.5)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            if enroll:
                db.execute("CREATE TABLE IF NOT EXISTS budgets "
                           "(client TEXT PRIMARY KEY, payload TEXT NOT NULL)")
                db.execute("INSERT INTO budgets VALUES (?, ?)", (key, replacement))
                return True
            if expected == replacement:
                return db.execute("SELECT 1 FROM budgets WHERE client=? AND payload=?",
                                  (key, expected)).fetchone() is not None
            return db.execute("UPDATE budgets SET payload=? WHERE client=? AND payload=?",
                              (replacement, key, expected)).rowcount == 1
    except sqlite3.Error:
        raise HistoryRecoveryRequired("History checkpoint unavailable or already enrolled") from None


def history_key(client):
    code = (client or "").strip().upper()
    if not code:
        raise HistoryDeferred("Missing historical client identity")
    return "angel:history:v1:" + hashlib.sha256(code.encode()).hexdigest()


def _matches_checkpoint(key, payload):
    # Diagnostics must never create, repair or advance a budget.
    uri = CHECKPOINT_DB.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=.1)) as db:
        return db.execute("SELECT 1 FROM budgets WHERE client=? AND payload=?",
                          (key, payload)).fetchone() is not None


class Admission(NamedTuple):
    wait: float
    cooldown: float
    strikes: int
    minute: int
    hour: int
    spacing_only: bool


def _delays(requests, background, now, low):
    gap = quota = 0.
    for queue, spacing, minute, hour in (
        (requests, 1., 45, 2400), (background, 10., 6, 360)
    ):
        if queue is background and not low:
            continue
        if queue:
            gap = max(gap, queue[-1] + spacing - now)
        for n, window in ((minute, 60), (hour, 3600)):
            if len(queue) >= n:
                quota = max(quota, queue[-n] + window - now)
    return gap, quota


def rolling_delay(requests, background, now, low):
    return max(_delays(requests, background, now, low))


def _redis():
    from app.services.cache.redis_client import redis_cache
    return redis_cache._r()


class HistoryStore:
    """One bounded record per client. WATCH covers both the read and server time.

    Keep an in-flight lease until the response has published its cooldown.
    Unsent reservations expire. An unresolved dispatch cannot be assumed safe
    after lease expiry because the broker may have returned a longer Retry-After.
    """
    def __init__(self, connection=_redis):
        self.connection = connection
        self.publisher = uuid.uuid4().hex

    async def health(self, client):
        """Read current shared state without reserving a request or pruning usage."""
        if not client or not client.strip():
            return "identity_missing"
        key = history_key(client)
        try:
            async with asyncio.timeout(.75):
                redis = self.connection()
                for attempt in range(3):
                    if attempt:
                        await asyncio.sleep(.025)
                    original = await redis.get(key)
                    if original is None:
                        return "recovery_required"
                    raw = original.decode() if isinstance(original, bytes) else original
                    if not await asyncio.to_thread(_matches_checkpoint, key, raw):
                        # A writer may be between SQLite commit and Redis EXEC.
                        continue
                    sec, usec = await redis.time()
                    if await redis.get(key) != original:
                        continue
                    now = sec + usec / 1e6
                    state = json.loads(raw)
                    if state.get("dispatched") and state["busy"] <= now:
                        return "recovery_required"
                    if state["until"] > now:
                        return "cooldown"
                    if any(t > now for t in state["feeds"].values()):
                        return "paused"
                    return "ok"
                return "recovery_required"
        except (sqlite3.Error, ValueError, KeyError, TypeError):
            return "recovery_required"
        except Exception:
            return "unavailable"

    async def enroll(self, key, *, verified_idle=False):
        """Offline first enrollment only. Never called by a worker or on restart."""
        if verified_idle is not True or await self.connection().get(key) is not None:
            raise HistoryRecoveryRequired("History enrollment requires verified idle and absent key")
        raw = json.dumps(dict(all=[], low=[], until=0, strikes=0, feeds={}, busy=0,
                              urgent=0, revision=uuid.uuid4().hex))
        await asyncio.to_thread(_checkpoint, key, None, raw, enroll=True)
        if not await self.connection().set(key, raw, nx=True):
            raise HistoryRecoveryRequired("History enrollment conflict")

    async def update(self, key, change):
        try:
            async with asyncio.timeout(2):
                for attempt in range(12):
                    if attempt:
                        await asyncio.sleep(.01)
                    async with self.connection().pipeline() as pipe:
                        try:
                            await pipe.watch(key)
                            original = raw = await pipe.get(key)
                            if raw is None:
                                raise HistoryRecoveryRequired("History state missing or not enrolled")
                            if isinstance(raw, bytes):
                                raw = raw.decode()
                            sec, usec = await pipe.time()
                            now = sec + usec / 1e6
                            if not await asyncio.to_thread(_checkpoint, key, raw, raw):
                                # Another process may be between its checkpoint and EXEC.
                                if attempt < 11:
                                    continue
                                raise HistoryRecoveryRequired("History state stale or unverified")
                            state = json.loads(raw)
                            for name in ("all", "low"):
                                state[name] = [t for t in state[name] if t > now - 3600]
                            state["feeds"] = {k: t for k, t in state["feeds"].items() if t > now}
                            result = change(state, now)
                            if json.dumps(state, allow_nan=False) == raw:
                                if await pipe.get(key) != original:
                                    continue
                                return result
                            # A unique revision prevents an old snapshot matching
                            # a later record with otherwise identical counters.
                            state["revision"] = uuid.uuid4().hex
                            payload = json.dumps(state, allow_nan=False)
                            if not await asyncio.to_thread(_checkpoint, key, raw, payload):
                                continue
                            pipe.multi()
                            # The checkpoint is permanent. Prune windows inside
                            # the record, never expire its identity after idle time.
                            pipe.set(key, payload)
                            await pipe.execute()
                            return result
                        except WatchError:
                            continue
        except HistoryDeferred:
            raise
        except Exception:
            raise HistoryDeferred("History coordinator unavailable") from None
        raise HistoryDeferred("History coordinator contention")

    async def confirm(self, key, owner, low):
        """Revalidate the committed reservation after authentication, before HTTP."""
        def check(s, now):
            if s.get("owner") != owner or s["busy"] <= now or s["until"] > now:
                raise HistoryRecoveryRequired("History reservation no longer valid")
            if low and (s["feeds"] or s["urgent"] > now):
                raise HistoryDeferred("History background delivery paused")
            s["dispatched"] = True
        await self.update(key, check)

    async def pause(self, key, paused):
        def change(s, now):
            if paused:
                s["feeds"][self.publisher] = now + 30
            else:
                s["feeds"].pop(self.publisher, None)
        await self.update(key, change)

    async def reserve(self, key, low, owner):
        def change(s, now):
            if s.get("dispatched") and s["busy"] <= now:
                raise HistoryRecoveryRequired("History dispatch outcome unverified")
            cooldown = max(0., s["until"] - now)
            if low and s["feeds"]:
                raise HistoryDeferred("Market delivery interrupted")
            gap, quota = _delays(s["all"], s["low"], now, low)
            other = max(cooldown, quota)
            if s["busy"] > now:
                other = max(other, 0.25)
            if low:
                other = max(other, s["urgent"] - now)
            wait = max(gap, other)
            if wait <= 0:
                s["all"].append(now)
                if low:
                    s["low"].append(now)
                else:
                    s["urgent"] = 0
                s["owner"], s["busy"] = owner, now + IN_FLIGHT_SECONDS
                s["was_low"] = low
            elif not low and wait <= 10:
                s["urgent"] = now + wait + 0.5
            return Admission(wait, cooldown, s["strikes"], sum(t > now - 60 for t in s["all"]),
                             len(s["all"]), gap > 0 and other == 0)
        return await self.update(key, change)

    async def finish(self, key, owner, delay=None, success=False, retry_at=0.):
        def change(s, now):
            if delay is not None:
                s["until"] = max(s["until"], now + delay, retry_at)
                s["strikes"] += 1
            if s.get("owner") == owner:
                # Login and transport may have taken time. Count from completion
                # conservatively so slow sends cannot compress rolling windows.
                for name in (("all", "low") if s["was_low"] else ("all",)):
                    if s[name]:
                        s[name][-1] = max(now, s[name][-1])
                    else:
                        # Reconciliation may occur after the original hour aged out.
                        s[name].append(now)
                s["busy"] = 0
                s.pop("owner")
                s.pop("dispatched", None)
                if success and s["until"] <= now:
                    s["strikes"] = 0
            return max(0., s["until"] - now)
        return await self.update(key, change)
