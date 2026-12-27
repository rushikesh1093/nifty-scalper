"""
MarketManager — orchestrates the full market data pipeline:
  1. AngelOne WebSocket feed  →  TickData
  2. TickData  →  Redis cache (LTP, full tick, pub/sub)
  3. TickData  →  TickWriter queue  →  PostgreSQL (ticks + 1m OHLC)
  4. On startup: instrument sync, historical OHLC seed, subscribe watchlist

Call market_manager.startup() from FastAPI lifespan.
"""
import asyncio
import logging
import math
from datetime import date, datetime, timedelta, timezone
from typing import Optional

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.base import AsyncSessionLocal
from app.db.models.instrument import Instrument, InstrumentType
from app.services.broker.angel_client import angel_client, history_budget
from app.services.broker.instrument_sync import sync_instruments, get_active_expiries, get_option_tokens
from app.services.cache.redis_client import redis_cache
from app.runtime.context import trading_day
from app.services.market_data.feed import market_feed, TickData
from app.services.market_data.tick_writer import tick_writer
from app.services.market_data.tick_publisher import TickPublisher
from app.services.market_data.clock_health import ClockHealth
from app.services.market_data.admission import rejection
from app.services.market_data.delivery_audit import DeliveryAudit

from app.services.market_data.prev_session import SESSION_OPEN, SESSION_CLOSE
from app.services.market_data.timestamps import IST, try_normalize_candle_timestamp
from app.services.trading.session_times import trading_day_bounds_utc

logger = logging.getLogger(__name__)

# How many strikes around ATM to subscribe (each side)
ATM_STRIKE_RADIUS = 10
# How many of the nearest expiries to subscribe. The option selector trades a
# 2-14 DTE expiry, so the day before an expiry (DTE 1) it picks NEXT week's;
# subscribing only the nearest left it with no quotes on those days.
WATCH_EXPIRIES = 2
# How many historical 1m candles to seed on startup
HISTORICAL_CANDLE_LIMIT = 390  # full trading day
# Spot / futures seed: this many calendar days back (covers a weekend plus a
# holiday), trimmed to the newest SEED_KEEP_CANDLES — yesterday's session plus
# today's, which is what the strategies' indicators warm up on.
SEED_LOOKBACK_DAYS = 6
SEED_KEEP_CANDLES = 500
# AngelOne's historical API knows the NSE indices by "999"-prefixed tokens; the
# short feed tokens (26000 / 26009 / 26017) return SUCCESS with zero candles.
# Candles are still stored under the feed token, which is what everything reads.
INDEX_HISTORICAL_TOKENS = {"26000": "99926000", "26009": "99926009", "26017": "99926017"}


def _history_end(now: datetime) -> datetime:
    """Start of the last closed market minute available to a weekday session."""
    minute = now.astimezone(IST).replace(second=0, microsecond=0) - timedelta(minutes=1)
    if minute.time() < SESSION_OPEN:
        minute = datetime.combine(minute.date() - timedelta(days=1), SESSION_CLOSE, IST)
    while minute.weekday() >= 5:
        minute = datetime.combine(minute.date() - timedelta(days=1), SESSION_CLOSE, IST)
    return min(minute, datetime.combine(minute.date(), SESSION_CLOSE, IST) - timedelta(minutes=1))


def _valid_bar(c):
    try:
        o, h, low, close = (float(c[k]) for k in ("open", "high", "low", "close"))
        vol = float(c.get("volume") or 0)
        return (all(map(math.isfinite, (o, h, low, close, vol)))
                and 0 < low <= min(o, close) <= max(o, close) <= h and vol >= 0)
    except (ValueError, TypeError, OverflowError, KeyError):
        return False


def _closed_session_rows(candles: list[dict]) -> list[dict]:
    now = datetime.now(IST).replace(second=0, microsecond=0)
    rows = {}
    for c in candles:
        t = try_normalize_candle_timestamp(c.get("timestamp"))
        if (t is not None and t.weekday() < 5 and not t.second and not t.microsecond
                and SESSION_OPEN <= t.time() < SESSION_CLOSE and t < now and _valid_bar(c)):
            rows[t] = c
    return [rows[t] for t in sorted(rows)]


def _chart_end(now, spot_closes):
    """Use matching complete broker sessions only for off-session option charts."""
    end = _history_end(now)
    if end.date() == now.astimezone(IST).date():
        return end
    last = spot_closes.get("NIFTY")
    if (last and last == spot_closes.get("BANKNIFTY") and last < end
            and end - last <= timedelta(days=SEED_LOOKBACK_DAYS)):
        return last
    return end


def _complete_close(candles):
    rows = _closed_session_rows(candles)
    if rows:
        last = try_normalize_candle_timestamp(rows[-1]["timestamp"])
        opening = datetime.combine(last.date(), SESSION_OPEN, IST)
        closing = datetime.combine(last.date(), SESSION_CLOSE, IST)
        count = (closing - opening) // timedelta(minutes=1)
        if len(rows) >= count and try_normalize_candle_timestamp(rows[-count]["timestamp"]) == opening:
            return last
    return None


async def fill_ohlc_gaps(candles: list[dict], exchange: str) -> int:
    """Write REST history into the ohlc table for minutes it does not have yet.
    Minutes lost while the backend was down or the feed dropped otherwise stay
    missing there for good (readiness: PREV_SESSION_INCOMPLETE / TODAY_CANDLE_GAPS).
    Never overwrites a live candle; never raises. Returns the rows offered."""
    from app.db.models.ohlc import OHLC
    from app.services.market_data.timestamps import try_normalize_candle_timestamp as _ts
    rows = []
    for c in candles:
        t = _ts(c.get("timestamp"))
        if (t is None or t.second or t.microsecond or t.weekday() >= 5
                or not SESSION_OPEN <= t.time() < SESSION_CLOSE or not _valid_bar(c)):
            continue
        rows.append({"token": c["token"], "symbol": c["symbol"], "exchange": exchange,
                     "interval": c.get("interval", "ONE_MINUTE"),
                     "timestamp": t.astimezone(timezone.utc),
                     "open": float(c["open"]), "high": float(c["high"]), "low": float(c["low"]),
                     "close": float(c["close"]), "volume": int(c.get("volume") or 0)})
    if not rows:
        return 0
    try:
        async with AsyncSessionLocal() as db:
            if db.bind.dialect.name == "postgresql":
                from sqlalchemy.dialects.postgresql import insert
            else:
                from sqlalchemy.dialects.sqlite import insert
            for k in range(0, len(rows), 500):
                await db.execute(insert(OHLC).values(rows[k:k + 500]).on_conflict_do_nothing(
                    index_elements=["token", "interval", "timestamp"]))
            await db.commit()
        return len(rows)
    except Exception as exc:
        logger.warning("ohlc gap fill failed for %s: %s", rows[0]["symbol"], exc)
        return 0


async def _read_session_rows(token, start, end):
    from app.db.models.ohlc import OHLC
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(OHLC).where(
            OHLC.token == token, OHLC.interval == "ONE_MINUTE",
            OHLC.timestamp >= start.astimezone(timezone.utc),
            OHLC.timestamp <= end.astimezone(timezone.utc)))
        rows = {}
        for row in result.scalars():
            stamp = row.timestamp
            if stamp.tzinfo is None:  # SQLite test stores UTC without an offset
                stamp = stamp.replace(tzinfo=timezone.utc)
            t = stamp.astimezone(IST)
            rows[t] = dict(token=token, symbol=row.symbol, interval=row.interval,
                           timestamp=t.isoformat(), open=row.open, high=row.high,
                           low=row.low, close=row.close, volume=row.volume or 0)
        return rows


def _verified_cache_times(cached, db, slots):
    """Confirm settled bars by value. Never overwrite a conflicting live bar."""
    seen = set()
    for row in cached:
        stamp = try_normalize_candle_timestamp(row.get("timestamp"))
        if stamp not in slots:
            continue
        if stamp in seen:
            raise RuntimeError("Duplicate settled candle in cache")
        seen.add(stamp)
        if stamp not in db:
            # Insertion/readback must establish the authoritative row first.
            continue
        expected = db[stamp]
        if (row.get("token", expected["token"]) != expected["token"]
                or row.get("symbol", expected.get("symbol")) != expected.get("symbol")
                or row.get("interval", "ONE_MINUTE") != "ONE_MINUTE"
                or not _valid_bar(row)
                or any(float(row.get(k) or 0) != float(expected[k])
                       for k in ("open", "high", "low", "close", "volume"))):
            raise RuntimeError(f"Cache candle conflict at {stamp.isoformat()}")
    return seen


async def recover_session_minutes(token, symbol, now, *, exchange="NSE", lot_size=1, expected=None,
                                  option=False, audit=None, status=None):
    """Recover closed session holes. Never interpolate, replace a bar or emit a tick."""
    if option and (exchange != "NFO" or not symbol.endswith(("CE", "PE"))):
        raise ValueError("Unverified option contract")
    if exchange == "NSE" and token in INDEX_HISTORICAL_TOKENS:
        history_token = INDEX_HISTORICAL_TOKENS[token]
    elif exchange == "NFO" and (option or symbol.endswith("FUT")) and isinstance(lot_size, int) and lot_size > 1:
        history_token = token
    else:
        raise ValueError("Unverified instrument or lot size")
    local = now.astimezone(IST)
    start = datetime.combine(local.date(), SESSION_OPEN, IST)
    end = min(local.replace(second=0, microsecond=0) - timedelta(minutes=2),
              datetime.combine(local.date(), SESSION_CLOSE, IST) - timedelta(minutes=1))
    if local.weekday() >= 5 or end < start:
        return 0
    db = await _read_session_rows(token, start, end)
    if option and any(row.get("symbol") != symbol for row in db.values()):
        raise RuntimeError("Option recovery contract conflict")
    if not db:
        if status is not None:
            status["waiting_for_anchor"] = True
            status["missing"] = None
            status["unconfirmed"] = 0
            status["pending_tail"] = None
        if expected:
            raise ValueError("No live session anchor")
        return 0
    # Require a later persisted bar during trading. A disconnected feed must
    # never turn into a synthetic stream driven by history alone.
    if status is not None:
        status.pop("waiting_for_anchor", None)
        status["pending_tail"] = (max(0, int((end - max(db)).total_seconds() // 60))
                                  if not option and local.time() < SESSION_CLOSE else 0)
    if option:
        start = max(start, min(db))
    if option or local.time() < SESSION_CLOSE:
        end = min(end, max(db))
    slots = {start + timedelta(minutes=i) for i in range((end - start).seconds // 60 + 1)}
    if any(row["symbol"] != symbol for row in db.values()):
        raise ValueError("Mismatched session symbol")
    missing = slots - db.keys()
    if expected is not None and missing != expected:
        raise ValueError("Session gaps changed")
    cached = await redis_cache.get_candles(token, "ONE_MINUTE", 500)
    cache_times = _verified_cache_times(cached, db, slots)
    if audit is not None:
        # Queued late messages can arrive continuously. Even without a pause in
        # receipt time the candles on both edges of a missing run can be partial.
        for t in missing:
            for boundary in (t - timedelta(minutes=1), t + timedelta(minutes=1)):
                if boundary in db:
                    audit.add(boundary)
    compare = (audit or set()) & db.keys() & slots
    unresolved = set()
    requested = missing | compare
    if status is not None:
        status["missing"] = len(missing)
        status["comparison_only"] = bool(compare and not missing and not (slots - cache_times))
        status["unconfirmed"] = len(compare)
    if requested:
        candles = await angel_client.get_candle_data(
            exchange=exchange, symbol_token=history_token, interval="ONE_MINUTE",
            option_repair=option,
            from_date=min(requested).strftime("%Y-%m-%d %H:%M"),
            to_date=max(requested).strftime("%Y-%m-%d %H:%M"))
        verified = {}
        for row in candles:
            if not isinstance(row, (list, tuple)) or len(row) < 6:
                raise ValueError("Malformed broker candle")
            stamp = datetime.fromisoformat(str(row[0]))
            if stamp.tzinfo is None:
                raise ValueError("Ambiguous broker time")
            t = stamp.astimezone(IST)
            if t not in requested:
                continue
            bar = dict(token=token, symbol=symbol, interval="ONE_MINUTE",
                       timestamp=t.isoformat(), open=row[1], high=row[2],
                       low=row[3], close=row[4], volume=row[5])
            if (t in verified or not _valid_bar(bar)
                    or not all(isinstance(v, (float, int)) and not isinstance(v, bool) for v in row[1:6])
                    or not float(row[5]).is_integer()):
                raise ValueError("Duplicate or invalid broker candle")
            if exchange == "NFO":
                bar["volume"] = int(float(row[5])) * lot_size
            verified[t] = bar
        if compare and status is not None:
            for t in sorted(compare):
                if t not in verified:
                    continue
                fields = [k for k in ("open", "high", "low", "close", "volume")
                          if db[t][k] != verified[t][k]]
                if fields:
                    status.setdefault("discrepancies", {})[t.isoformat()] = fields
                status["compared"] = status.get("compared", 0) + 1
                audit.discard(t)
            status["unconfirmed"] = len(compare - verified.keys())
        unresolved = missing - verified.keys()
        if unresolved and not option:
            raise ValueError("Incomplete broker response")
        if unresolved:
            # Illiquid contracts can have genuinely empty minutes. Do not
            # create zero-volume prices or discard verified traded minutes.
            missing -= unresolved
            slots -= unresolved
        if missing:
            if not await fill_ohlc_gaps([verified[t] for t in sorted(missing)], exchange):
                raise RuntimeError("Candle insertion failed")
            db = await _read_session_rows(token, start, end)
    if slots - db.keys() or any(not _valid_bar(db[t]) or db[t]["symbol"] != symbol for t in slots):
        raise RuntimeError("Unverified candle after database readback")
    for t in missing:
        if any(db[t][k] != verified[t][k] for k in ("open", "high", "low", "close", "volume")):
            # A concurrent writer may have won the insert. Preserve its values
            # and require reconciliation before reporting successful recovery.
            if audit is not None:
                audit.add(t)
            raise RuntimeError(f"Concurrent candle conflict at {t.isoformat()}")
    absent = slots - _verified_cache_times(cached, db, slots)
    if absent:
        await redis_cache.merge_history(token, [db[t] for t in sorted(absent)])
        check = await redis_cache.get_candles(token, "ONE_MINUTE", 500)
        if slots - _verified_cache_times(check, db, slots):
            raise RuntimeError("Cache recovery incomplete")
    if status is not None:
        status["missing"] = len(unresolved)
        if missing or absent:
            status["last_recovery"] = local.isoformat()
    return len(missing | absent)


class MarketManager:
    def __init__(self):
        self.publisher = TickPublisher(redis_cache)
        self._repair_task = None
        self.recovery = {}
        self.chart_seed = {}
        self._broker_closes = {}
        self.clock = ClockHealth()
        self.audit = DeliveryAudit()
        self._watch_symbols = {}
        self._option_repair_task = None
        self._clock_task = None
        self._published = {}
        self.cache_rejections = 0
        self.cache_failures = 0
        self.future_quotes = 0
        self._watch_key = None
        self._watch_updated = None
        self._watch_tokens = set()
        self._watch_expiry = {}
        self._watch_task = None
        self._futures_task = None
        self._future_expiries = {}
        self._anchors = []

    async def _refresh_instruments(self, db: AsyncSession) -> None:
        try:
            count = await sync_instruments(db)
        except httpx.HTTPError as exc:
            day = trading_day()
            start, end = trading_day_bounds_utc(day)
            refreshed = func.coalesce(Instrument.updated_at, Instrument.created_at)
            cached = await db.scalar(select(func.count()).select_from(Instrument).where(
                Instrument.exchange == "NFO", Instrument.name == "NIFTY",
                Instrument.instrument_type == InstrumentType.OPTIDX,
                Instrument.is_active.is_(True), Instrument.expiry >= day,
                refreshed >= start, refreshed < end,
            ))
            if not cached:
                raise
            logger.warning("Instrument download failed (%s). Using today's cached master "
                           "with %d active NIFTY options.", type(exc).__name__, cached)
            return
        logger.info("Synced %d instruments", count)

    async def startup(self):
        """Full startup sequence. Called from FastAPI lifespan."""
        logger.info("=== MarketManager startup ===")
        # Collect host evidence even when broker initialization fails or stalls.
        if self._clock_task is None or self._clock_task.done():
            self.clock.begin(settings.LOG_DIR)
            self._clock_task = asyncio.create_task(self.clock.monitor(market_feed.guard.status))

        # 0. Pre-flight: verify credentials are configured
        if not settings.angel_credentials_configured:
            raise RuntimeError(
                "AngelOne credentials are not configured. "
                "Set ANGEL_API_KEY, ANGEL_CLIENT_ID, ANGEL_PASSWORD, "
                "ANGEL_TOTP_SECRET in your .env file."
            )

        # 1-2. AngelOne session: reuse the one cached in Redis when AngelOne still
        # accepts it, otherwise log in (login() caches the new session itself).
        await angel_client.resume_or_login()
        logger.info("AngelOne session ready")

        # 3. Sync instrument master
        async with AsyncSessionLocal() as db:
            await self._refresh_instruments(db)

        # Seed spot history before choosing the ATM strikes.
        # The strategy_runner reads spot candles from Redis
        # (`get_candles(spot_token, "ONE_MINUTE")`), but the watchlist
        # only contains NFO option tokens.  Without this, the spot candle
        # keys stay empty and no strategies can run.
        spot_tokens = [
            (settings.NIFTY_TOKEN,    "NIFTY",     "NSE"),
            (settings.BANKNIFTY_TOKEN,"BANKNIFTY", "NSE"),
        ]
        self._broker_closes.clear()
        for s_token, s_name, s_exchange in spot_tokens:
            tick_writer.register_symbol(s_token, s_name)
            try:
                await self._seed_one_token_exchange(s_token, s_name, s_exchange)
            except Exception as exc:
                logger.warning("Spot OHLC seed error for %s: %s", s_name, exc)

        watchlist = await self._build_watchlist()
        logger.info("Watchlist: %d tokens", len(watchlist))

        # 5c. Nearest-expiry index futures: the spot index carries no volume, and
        # the ORB rule reads volume off the future. Published as fut_token:<NAME>.
        fut_tokens = await self._nearest_futures()
        await self._publish_futures(fut_tokens, datetime.now(IST))
        for f_token, f_symbol, f_name in fut_tokens:
            tick_writer.register_symbol(f_token, f_symbol)
            try:
                await self._seed_one_token_exchange(f_token, f_symbol, "NFO")
            except Exception as exc:
                logger.warning("Futures OHLC seed error for %s: %s", f_symbol, exc)

        # 5d. Option watchlist history in the BACKGROUND: ~170 tokens at AngelOne's
        # rate limit take minutes, only the option charts read it, and the spot /
        # futures history above is what the strategies need. Startup no longer
        # waits for it (it blocked the API for ~7 minutes on 23 Oct).
        self._option_seed_task = asyncio.create_task(self._seed_option_history(watchlist))

        # 6. Register tick handler
        market_feed.add_async_handler(self._on_tick)

        # 7. Subscribe to watchlist
        nfo_tokens = [t for t, _ in watchlist] + [t for t, _, _ in fut_tokens]
        # Core NSE underlyings — VIX is subscribed separately below
        nse_tokens = [settings.NIFTY_TOKEN, settings.BANKNIFTY_TOKEN]
        market_feed.subscribe("NFO", nfo_tokens)
        market_feed.subscribe("NSE", nse_tokens)

        # 8. Start TickWriter
        await tick_writer.start()

        # Register symbol names
        for token, symbol in watchlist:
            tick_writer.register_symbol(token, symbol)

        # 8b. Also subscribe India VIX so the VIX gate in strategy_runner works.
        # Use settings.VIX_TOKEN — single source of truth.
        market_feed.subscribe("NSE", [settings.VIX_TOKEN])
        tick_writer.register_symbol(settings.VIX_TOKEN, "INDIA VIX")
        logger.info("Subscribed India VIX token %s", settings.VIX_TOKEN)

        # 9. Start WebSocket feed
        anchors = spot_tokens + [(token, symbol, "NFO") for token, symbol, _ in fut_tokens]
        self._anchors = anchors
        market_feed.guard.configure(anchors)
        self.clock.track(anchors)
        self.publisher.start()
        await market_feed.start()
        self._watch_task = asyncio.create_task(self._follow_spot())
        self._futures_task = asyncio.create_task(self._follow_futures())
        self._repair_task = asyncio.create_task(self._repair_minutes(anchors))
        self._option_repair_task = asyncio.create_task(self._repair_options())
        logger.info("=== MarketManager startup complete ===")

    async def _repair_options(self):
        # One rotating contract per pass. The broker history limiter is shared
        # with seeding. Keep this work independent of the live reader and indices.
        while True:
            await asyncio.sleep(4)
            if history_budget.paused or history_budget.until > history_budget.clock():
                continue
            now = datetime.now(IST)
            until = datetime.combine(now.date(), SESSION_CLOSE, IST) + timedelta(minutes=20)
            if now.weekday() >= 5 or now.time() < SESSION_OPEN or now > until:
                continue
            candidates = [t for t in self._watch_symbols
                          if self._watch_expiry.get(t, date.min) >= now.date()
                          and (t in self._watch_tokens or self.audit.suspect.get(t))
                          and now.timestamp() - self.audit.checked.get(t, 0) >= 180]
            if not candidates:
                continue
            token = min(candidates, key=lambda t: self.audit.checked.get(t, 0))
            self.audit.checked[token] = now.timestamp()
            symbol = self._watch_symbols[token]
            status = self.audit.options.setdefault(token, {"recovered": 0, "symbol": symbol})
            try:
                await self._repair_one(token, symbol, "NFO", now, status, option=True)
            except Exception as exc:
                status["error"] = type(exc).__name__
                logger.warning("Option recovery deferred for %s (%s)", token, type(exc).__name__)

    async def _repair_one(self, token, symbol, exchange, now, status, option=False):
        if status.get("day") != now.date().isoformat():
            status.clear()
            status.update(day=now.date().isoformat(), symbol=symbol, recovered=0)
        status["checked"] = now.isoformat()
        status["comparison_only"] = False
        lot = await self._lot_size(token) if exchange == "NFO" else 1
        suspect = self.audit.suspect.setdefault(token, set())
        suspect.intersection_update({t for t in suspect if t.date() == now.date()})
        count = await recover_session_minutes(token, symbol, now, exchange=exchange,
                                              lot_size=lot, option=option, audit=suspect,
                                              status=status)
        status["recovered"] += count
        status.pop("error", None)
        if count:
            logger.info("Confirmed %d recovered minutes for %s", count, symbol)


    async def _seed_option_history(self, watchlist) -> None:
        try:
            await self._seed_historical_ohlc(watchlist)
        except asyncio.CancelledError:
            raise
        except Exception as exc:                 # never takes the app down
            self.chart_seed["error"] = type(exc).__name__
            logger.warning("Background option history seed failed: %s", exc)

    async def _repair_minutes(self, anchors):
        while True:
            await asyncio.sleep(60)
            now = datetime.now(IST)
            until = datetime.combine(now.date(), SESSION_CLOSE, IST) + timedelta(minutes=5)
            if now.weekday() >= 5 or now.time() < SESSION_OPEN or now > until:
                continue
            for token, symbol, exchange in tuple(anchors):
                if (token, symbol, exchange) not in anchors:
                    continue
                # Publish one completed check. Do not mix the previous HTTP
                # failure with the next check's partially updated fields.
                status = dict(self.recovery.get(symbol, {"recovered": 0}))
                status.pop("http_status", None)
                status["checked"] = now.isoformat()
                try:
                    await self._repair_one(token, symbol, exchange, now, status)
                except Exception as exc:
                    status["error"] = type(exc).__name__
                    if isinstance(exc, httpx.HTTPStatusError):
                        status["http_status"] = exc.response.status_code
                    logger.warning("Minute recovery deferred for %s (%s)", symbol, type(exc).__name__)
                if (token, symbol, exchange) in anchors:
                    self.recovery[symbol] = status

    async def shutdown(self):
        if self._futures_task:
            self._futures_task.cancel()
            await asyncio.gather(self._futures_task, return_exceptions=True)
            self._futures_task = None
        if self._option_repair_task:
            self._option_repair_task.cancel()
            await asyncio.gather(self._option_repair_task, return_exceptions=True)
            self._option_repair_task = None
        if self._clock_task:
            self._clock_task.cancel()
            await asyncio.gather(self._clock_task, return_exceptions=True)
            self._clock_task = None
        if self._repair_task:
            self._repair_task.cancel()
            await asyncio.gather(self._repair_task, return_exceptions=True)
            self._repair_task = None
        if self._watch_task:
            self._watch_task.cancel()
            await asyncio.gather(self._watch_task, return_exceptions=True)
            self._watch_task = None
        task = getattr(self, "_option_seed_task", None)
        if task is not None and not task.done():
            task.cancel()
        await market_feed.stop()
        await self.publisher.stop()
        await tick_writer.stop()
        # No logout here: the session stays cached in Redis so the next start can
        # reuse it (resume_or_login) instead of logging in again. It expires on its
        # own; POST /api/v1/auth/logout still ends it explicitly.
        logger.info("MarketManager shutdown complete.")

    # ── Tick handler ──────────────────────────────────────────────────────────

    async def _on_tick(self, tick: TickData):
        """Central tick dispatcher — runs for every WebSocket tick."""
        # Feed dispatch awaits each handler. Keep out-of-order packets in the
        # raw audit stream without letting them replace newer prices in Redis.
        self.clock.record(tick)
        previous, exchanged = self._published.get(tick.token, (tick.received_at, 0))
        reason = rejection(tick.received_at, tick.exchange_ts, tick.ltp, previous, exchanged)
        if reason:
            if reason == "future":
                self.future_quotes += 1
            self.cache_rejections += 1
            await tick_writer.push(tick)
            return
        self.audit.observe(tick.token, previous, tick.received_at)
        tick_dict = {
            "token":        tick.token,
            "exchange":     tick.exchange,
            "ltp":          tick.ltp,
            "open":         tick.open,
            "high":         tick.high,
            "low":          tick.low,
            "close":        tick.close,
            "volume":       tick.volume,
            "oi":           tick.oi,
            "best_bid":     tick.best_bid,
            "best_ask":     tick.best_ask,
            "best_bid_qty": tick.best_bid_qty,
            "best_ask_qty": tick.best_ask_qty,
            "exchange_ts":  tick.exchange_ts,
            "ts":           tick.received_at.isoformat(),
        }

        if self.publisher.task is not None:
            # A single ordered Redis worker owns all network I/O. Socket processing
            # and raw evidence must not wait for the previous snapshot's ACK.
            self.publisher.submit(tick_dict)
            self._published[tick.token] = (tick.received_at, tick.exchange_ts or exchanged)
            await tick_writer.push(tick)
            return

        try:
            # Cache LTP and full tick
            await redis_cache.set_snapshot(tick.token, tick_dict)
            self._published[tick.token] = (tick.received_at, tick.exchange_ts or exchanged)
            # Pub/sub for WebSocket broadcast to frontend
            await redis_cache.publish_tick(tick.token, tick_dict)
        except Exception as exc:
            self.cache_failures += 1
            logger.warning("Redis write failed for tick token=%s: %s", tick.token, exc)
            # Continue to DB queue even if Redis is temporarily unavailable

        # Queue for DB write — do this outside the Redis try/except so DB
        # writes are not affected by Redis blips.
        await tick_writer.push(tick)

    # ── Watchlist builder ─────────────────────────────────────────────────────

    async def _follow_spot(self):
        """Track the recorder's strike range without blocking websocket reads."""
        while True:
            try:
                now = datetime.now(IST)
                if (now.weekday() < 5 and now.hour >= 9 and now.time() < SESSION_CLOSE
                        and market_feed.is_connected):
                    try:
                        await self.audit.check_vix(settings.VIX_TOKEN, redis_cache, market_feed)
                    except Exception as exc:
                        logger.warning("VIX refresh failed (%s)", type(exc).__name__)
                    await self._refresh_watchlist(now)
                    await self.audit.check_quotes(self._watch_tokens, redis_cache, market_feed)
            except Exception:
                logger.exception("Watchlist refresh failed; retrying on the next pass")
            await asyncio.sleep(10)

    async def _refresh_watchlist(self, now):
        spots = {}
        for name, token, step in (("NIFTY", settings.NIFTY_TOKEN, 50),
                                  ("BANKNIFTY", settings.BANKNIFTY_TOKEN, 100)):
            raw = await redis_cache.get_ltp(token)
            if not raw:
                bars = await redis_cache.get_candles(token, "ONE_MINUTE", 1)
                raw = bars[-1].get("close") if bars else None
            price = float(raw or 0)
            if math.isfinite(price) and price > 0:
                spots[name] = round(price / step) * step
        if not spots:
            return
        key = (now.date(), tuple(spots.items()))
        if (key != self._watch_key or self._watch_updated is None
                or now - self._watch_updated >= timedelta(minutes=5)):
            rows = await self._build_watchlist(spots, now.date())
            self._watch_updated = now
            self._watch_tokens = {str(t) for t, _ in rows}
            per_index = 2 * WATCH_EXPIRIES * (2 * ATM_STRIKE_RADIUS + 1)
            # Incomplete master: subscribe to available contracts and retry discovery.
            self._watch_key = key if len(self._watch_tokens) == per_index * len(spots) else None

        # Keep displaced strikes through expiry: an open book or a delayed
        # recorder may still need them. Never remove index, future or manual tokens.
        sent = set(market_feed.sent_nfo())
        expired = sorted(t for t, expiry in self._watch_expiry.items() if expiry < now.date())
        for i in range(0, len(expired), 50):
            batch = expired[i:i+50]
            await market_feed.send_unsubscribe("NFO", batch)
            for t in batch:
                self._watch_expiry.pop(t, None)
                self._watch_symbols.pop(t, None)
                self.audit.suspect.pop(t, None)
                self.audit.options.pop(t, None)
                self.audit.checked.pop(t, None)
                self.audit.sent_at.pop(t, None)
        missing = sorted(self._watch_tokens - sent)
        for i in range(0, len(missing), 50):
            await market_feed.send_subscribe("NFO", missing[i:i+50])
            if i + 50 < len(missing):
                await asyncio.sleep(0.05)

    async def _build_watchlist(self, spots=None, as_of=None) -> list[tuple[str, str]]:
        """
        Returns list of (token, symbol) for:
          - Nifty CE/PE, the WATCH_EXPIRIES nearest expiries, ATM ± ATM_STRIKE_RADIUS strikes
          - BankNifty CE/PE, the same
        Startup may seed from history. Refreshes use only supplied market prices.
        """
        result = []
        async with AsyncSessionLocal() as db:
            for underlying in ["NIFTY", "BANKNIFTY"]:
                if spots is not None and underlying not in spots:
                    continue
                expiries = await get_active_expiries(db, underlying, as_of=as_of or trading_day())
                if not expiries:
                    logger.warning("No expiries found for %s", underlying)
                    continue


                # Get approximate ATM from spot LTP via REST
                spot_ltp = spots[underlying] if spots is not None else await self._get_spot_ltp(underlying)
                if spot_ltp:
                    step = 50 if underlying == "NIFTY" else 100
                    atm = round(spot_ltp / step) * step
                    low  = atm - ATM_STRIKE_RADIUS * step
                    high = atm + ATM_STRIKE_RADIUS * step
                    strike_range = (low, high)
                else:
                    # Could not get spot LTP — cap to 2× ATM_STRIKE_RADIUS so we
                    # don't flood AngelOne with 200+ token subscriptions.
                    # Use a wide but bounded fallback range around a typical ATM.
                    step = 50 if underlying == "NIFTY" else 100
                    default_atm = 23000 if underlying == "NIFTY" else 50000
                    low  = default_atm - ATM_STRIKE_RADIUS * step
                    high = default_atm + ATM_STRIKE_RADIUS * step
                    strike_range = (low, high)
                    logger.warning(
                        "[%s] Spot LTP unavailable — using fallback strike range "
                        "%.0f–%.0f for initial watchlist.",
                        underlying, low, high,
                    )

                for expiry in expiries[:WATCH_EXPIRIES]:
                    instruments = await get_option_tokens(db, underlying, expiry, strike_range)
                    for inst in instruments:
                        result.append((inst.token, inst.symbol))
                        self._watch_expiry[str(inst.token)] = expiry
                        self._watch_symbols[str(inst.token)] = inst.symbol
                        tick_writer.register_symbol(inst.token, inst.symbol)
                    logger.info("[%s] watchlist: %d options for expiry %s",
                                underlying, len(instruments), expiry)

        return result

    async def _get_spot_ltp(self, underlying: str) -> Optional[float]:
        token = settings.NIFTY_TOKEN if underlying == "NIFTY" else settings.BANKNIFTY_TOKEN
        # Try Redis first (already populated on restart), then REST
        try:
            cached = await redis_cache.get_ltp(token)
            if cached and math.isfinite(cached) and cached > 0:
                return cached
        except Exception:
            pass
        try:
            quote = await angel_client.get_ltp("NSE", token, underlying)
            price = float(quote.get("ltp", 0))
            if math.isfinite(price) and price > 0:
                return price
        except Exception as exc:
            logger.warning("Could not fetch spot LTP for %s: %s", underlying, exc)
        try:
            candles = _closed_session_rows(await redis_cache.get_candles(token, "ONE_MINUTE", 10))
            if candles:
                price = float(candles[-1]["close"])
                if math.isfinite(price) and price > 0:
                    logger.info("Using %s candle close %.2f for watchlist strikes", underlying, price)
                    return price
        except Exception as exc:
            logger.warning("Could not read spot candles for %s: %s", underlying, exc)
        return None

    # ── Historical OHLC seed ──────────────────────────────────────────────────

    async def _seed_historical_ohlc(self, watchlist: list[tuple[str, str]]):
        """
        Load watchlist history through the latest closed market minute into Redis.
        """
        end = _chart_end(datetime.now(IST), self._broker_closes)
        self.chart_seed = dict(session=end.date().isoformat(), total=len(watchlist),
                               pending=len(watchlist), failed=0, loaded=0,
                               verified_at_seed={}, failed_tokens=[])
        from_dt = f"{end.date()} 09:15"
        to_dt = end.strftime("%Y-%m-%d %H:%M")

        logger.info("Seeding historical OHLC for %d tokens...", len(watchlist))
        failed = []
        for token, symbol in watchlist:
            # Keep the single background seeder asleep during endpoint-wide
            # backoff rather than dropping the entire remaining chart queue.
            while history_budget.until > history_budget.clock() or history_budget.paused:
                await asyncio.sleep(min(10., max(1., history_budget.until - history_budget.clock())))
            try:
                report = await self._seed_one_token(token, symbol, from_dt, to_dt)
                self.chart_seed["loaded"] += 1
                state = report["state"] if report else "unavailable"
                counts = self.chart_seed["verified_at_seed"]
                counts[state] = counts.get(state, 0) + 1
            except Exception as exc:
                self.chart_seed["failed"] += 1
                logger.warning("Chart seed for %s failed (%s)", token, type(exc).__name__)
                failed.append(token)
                self.chart_seed["failed_tokens"].append(str(token))
            self.chart_seed["pending"] -= 1
        errors = len(failed)
        if failed:
            logger.warning("Option history missing for %s: %s", end.date(), ", ".join(failed))
        logger.info(
            "Historical OHLC seed complete. %d OK, %d errors.",
            len(watchlist) - errors, errors
        )

    async def _seed_one_token(self, token: str, symbol: str, from_dt: str, to_dt: str):
        """
        Seed 1m candles for an NFO option token into Redis.
        Falls back to today's OHLC table if AngelOne 403s.
        """
        candle_dicts: list[dict] = []

        # Attempt 1: AngelOne REST
        try:
            candles = await angel_client.get_candle_data(
                exchange="NFO",
                symbol_token=token,
                interval="ONE_MINUTE",
                from_date=from_dt,
                to_date=to_dt,
                option_chart=True,
            )
            if candles:
                candle_dicts = [
                    {
                        "token":     token,
                        "symbol":    symbol,
                        "interval":  "ONE_MINUTE",
                        "timestamp": row[0],
                        "open":      row[1],
                        "high":      row[2],
                        "low":       row[3],
                        "close":     row[4],
                        "volume":    row[5] if len(row) > 5 else 0,
                    }
                    for row in candles
                ]
                candle_dicts = await self._rest_candles_to_feed_units(token, "NFO", candle_dicts)
        except Exception as exc:
            logger.debug("AngelOne seed error for token %s: %s — trying DB", token, exc)

        # Attempt 2: DB fallback
        if not candle_dicts:
            try:
                from app.db.models.ohlc import OHLC
                from sqlalchemy import select
                from datetime import timezone as _tz, timedelta as _td
                _IST = _tz(_td(hours=5, minutes=30))
                session_open_utc = datetime.fromisoformat(from_dt).replace(tzinfo=IST).astimezone(_tz.utc)
                session_end_utc = datetime.fromisoformat(to_dt).replace(tzinfo=IST).astimezone(_tz.utc)
                async with AsyncSessionLocal() as db:
                    result = await db.execute(
                        select(OHLC)
                        .where(
                            OHLC.token    == token,
                            OHLC.symbol   == symbol,
                            OHLC.interval == "ONE_MINUTE",
                            OHLC.timestamp >= session_open_utc,
                            OHLC.timestamp <= session_end_utc,
                        )
                        .order_by(OHLC.timestamp.asc())
                        .limit(500)
                    )
                    rows = result.scalars().all()

                if rows:
                    candle_dicts = [
                        {
                            "token":     token,
                            "symbol":    symbol,
                            "interval":  "ONE_MINUTE",
                            "timestamp": row.timestamp.replace(tzinfo=_tz.utc)
                                            .astimezone(_IST).isoformat(),
                            "open":      float(row.open),
                            "high":      float(row.high),
                            "low":       float(row.low),
                            "close":     float(row.close),
                            "volume":    int(row.volume or 0),
                        }
                        for row in rows
                    ]
                    candle_dicts = _closed_session_rows(candle_dicts)
            except Exception as exc2:
                logger.debug("DB fallback seed error for token %s: %s", token, exc2)

        # A slow chart backfill must never erase minutes appended by the feed.
        start = datetime.fromisoformat(from_dt).replace(tzinfo=IST)
        end = datetime.fromisoformat(to_dt).replace(tzinfo=IST)
        candle_dicts = [c for c in candle_dicts
                        if (t := try_normalize_candle_timestamp(c["timestamp"])) and start <= t <= end]
        if candle_dicts:
            await redis_cache.merge_option_history(token, candle_dicts)
            from app.services.market_data.chart_integrity import inspect_key
            return await inspect_key(redis_cache, str(token), symbol,
                                     self._watch_expiry.get(str(token)), end)
        else:
            raise RuntimeError(f"No candle data (REST or DB) for token {token}")

    async def _seed_one_token_exchange(self, token: str, symbol: str, exchange: str = "NFO"):
        """
        Seed historical 1m OHLC for a single token into Redis (supports any exchange).

        Strategy:
          1. Try AngelOne REST historical API.
          2. On failure (403, empty response, or any exception), fall back to
             today's candles already written to the local OHLC table by tick_writer.
             This handles the common case where the container restarts mid-session
             and AngelOne refuses the historical call — the DB already has candles
             from earlier in the same day.
        """
        from datetime import timedelta as _seed_td
        end = _history_end(datetime.now(IST))
        today = end.date()
        from_dt = f"{today - _seed_td(days=SEED_LOOKBACK_DAYS)} 09:15"
        to_dt = end.strftime("%Y-%m-%d %H:%M")

        candle_dicts: list[dict] = []

        # ── Attempt 1: AngelOne historical REST ────────────────────────────────
        try:
            candles = await angel_client.get_candle_data(
                exchange=exchange,
                symbol_token=(INDEX_HISTORICAL_TOKENS.get(token, token)
                              if exchange == "NSE" else token),
                interval="ONE_MINUTE",
                from_date=from_dt,
                to_date=to_dt,
            )
            if candles:
                from datetime import timezone as _tz, timedelta as _td
                _IST = _tz(_td(hours=5, minutes=30))
                candle_dicts = [
                    {
                        "token":     token,
                        "symbol":    symbol,
                        "interval":  "ONE_MINUTE",
                        "timestamp": row[0],
                        "open":      row[1],
                        "high":      row[2],
                        "low":       row[3],
                        "close":     row[4],
                        "volume":    row[5] if len(row) > 5 else 0,
                    }
                    for row in candles
                ]
                candle_dicts = await self._rest_candles_to_feed_units(token, exchange, candle_dicts)
                if exchange == "NSE" and symbol in ("NIFTY", "BANKNIFTY"):
                    self._broker_closes[symbol] = _complete_close(candle_dicts)
                logger.info(
                    "Seeded %d candles for %s (%s/%s) from AngelOne REST",
                    len(candle_dicts), symbol, exchange, token,
                )
                await fill_ohlc_gaps(candle_dicts, exchange)
            else:
                logger.info(
                    "No historical candles from AngelOne for %s — will try DB fallback",
                    symbol,
                )
        except Exception as exc:
            logger.warning(
                "AngelOne historical seed failed for %s (%s/%s): %s — trying DB fallback",
                symbol, exchange, token, exc,
            )

        # ── Attempt 2: DB fallback — today's OHLC already written by tick_writer ─
        if not candle_dicts:
            try:
                from app.db.models.ohlc import OHLC
                from sqlalchemy import select
                from datetime import timezone as _tz, timedelta as _td

                _IST = _tz(_td(hours=5, minutes=30))
                # 09:15 IST = 03:45 UTC
                import datetime as _dt_mod
                session_open_utc = _dt_mod.datetime.combine(
                    today - _seed_td(days=SEED_LOOKBACK_DAYS), _dt_mod.time(3, 45),
                    tzinfo=_tz.utc  # 09:15 IST
                )

                async with AsyncSessionLocal() as db:
                    result = await db.execute(
                        select(OHLC)
                        .where(
                            OHLC.token    == token,
                            OHLC.interval == "ONE_MINUTE",
                            OHLC.timestamp >= session_open_utc,
                        )
                        .order_by(OHLC.timestamp.desc())
                        .limit(SEED_KEEP_CANDLES)
                    )
                    rows = list(reversed(result.scalars().all()))

                if rows:
                    candle_dicts = [
                        {
                            "token":     token,
                            "symbol":    symbol,
                            "interval":  "ONE_MINUTE",
                            # Store as IST ISO string to match tick_writer format
                            "timestamp": row.timestamp.replace(tzinfo=_tz.utc)
                                            .astimezone(_IST).isoformat(),
                            "open":      float(row.open),
                            "high":      float(row.high),
                            "low":       float(row.low),
                            "close":     float(row.close),
                            "volume":    int(row.volume or 0),
                        }
                        for row in rows
                    ]
                    candle_dicts = _closed_session_rows(candle_dicts)
                    logger.info(
                        "DB fallback: seeded %d candles for %s from OHLC table "
                        "(earliest %s)",
                        len(candle_dicts), symbol,
                        candle_dicts[0]["timestamp"] if candle_dicts else None,
                    )
                else:
                    logger.info(
                        "DB fallback: no today candles in OHLC table for %s — "
                        "strategies will wait for live candles to accumulate",
                        symbol,
                    )
            except Exception as exc2:
                logger.warning("DB fallback seed error for %s: %s", symbol, exc2)

        if candle_dicts:
            await redis_cache.set_candles(token, "ONE_MINUTE", candle_dicts[-SEED_KEEP_CANDLES:])

    async def _rest_candles_to_feed_units(self, token: str, exchange: str,
                                          candles: list[dict]) -> list[dict]:
        """Make REST history match the candles the live feed builds:
          - AngelOne's historical F&O volume is in LOTS, the feed's in units
            (quantity): on 23 Oct the same minutes differed ~65x, the NIFTY lot
            size, so after a mid-session restart every live minute looked like a
            volume surge to the ORB and regime volume tests. NFO volume is scaled
            by the instrument's lot size.
          - the still-forming current minute is dropped: the live builder emits
            that minute when it closes, and keeping both left a duplicate."""
        out = _closed_session_rows(candles)
        if exchange == "NFO":
            lot = await self._lot_size(token)
            if lot and lot > 1:
                for c in out:
                    c["volume"] = int((c.get("volume") or 0) * lot)
        return out

    async def _lot_size(self, token: str) -> Optional[int]:
        cache = self.__dict__.setdefault("_lot_cache", {})
        if token in cache:
            return cache[token]
        try:
            from sqlalchemy import select
            from app.db.models.instrument import Instrument
            async with AsyncSessionLocal() as db:
                lot = (await db.execute(select(Instrument.lot_size).where(
                    Instrument.token == token).limit(1))).scalar_one_or_none()
        except Exception as exc:
            logger.debug("lot size lookup failed for %s: %s", token, exc)
            lot = None
        if lot:
            cache[token] = lot
        return lot

    async def _follow_futures(self):
        # Independent of spot movement, option discovery and socket availability.
        while True:
            try:
                await self._refresh_futures(datetime.now(IST))
            except Exception:
                logger.exception("Futures renewal failed; retrying in 60 seconds")
            await asyncio.sleep(60)

    async def _publish_futures(self, rows, now):
        if self._future_expiries is None:
            return  # A failed query is not evidence that contracts disappeared.
        for name in {"NIFTY", "BANKNIFTY"} - {name for _, _, name in rows}:
            await redis_cache.delete(f"fut_token:{name}")
        for token, _, name in rows:
            # Bridge long weekends, but never carry an expired contract forward.
            end = datetime.combine(self._future_expiries[token] + timedelta(days=1),
                                   datetime.min.time(), IST)
            ttl = min(4 * 86400, int((end - now).total_seconds()))
            if ttl > 0:
                await redis_cache.set(f"fut_token:{name}", token, ttl=ttl)

    async def _refresh_futures(self, now):
        if now.weekday() >= 5 or (now.hour, now.minute) < (8, 30) or now.time() >= SESSION_CLOSE:
            return
        rows = await self._nearest_futures(now.date())
        if self._future_expiries is None:
            return
        old = {t: s for t, s, ex in self._anchors if ex == "NFO"}
        current = {t: s for t, s, _ in rows}
        changed = [(t, s) for t, s in current.items() if old.get(t) != s]
        for token, symbol in changed:
            tick_writer.register_symbol(token, symbol)
        missing = sorted(current.keys() - set(market_feed.sent_nfo()))
        if missing:
            await market_feed.send_subscribe("NFO", missing)
        await self._publish_futures(rows, now)
        if old == current:
            return  # Never reset live feed/clock evidence on an ordinary renewal.
        stale = sorted(old.keys() - current.keys())
        if stale:
            await market_feed.send_unsubscribe("NFO", stale)
        spots = [row for row in self._anchors if row[2] != "NFO"]
        self._anchors[:] = spots + [(t, s, "NFO") for t, s in current.items()]
        for symbol in set(old.values()) - set(current.values()):
            self.recovery.pop(symbol, None)
        market_feed.guard.configure(self._anchors)
        self.clock.track(self._anchors)
        logger.info("Futures anchors refreshed for %s: %s", now.date(), current)
        for token, symbol in changed:
            try:
                await self._seed_one_token_exchange(token, symbol, "NFO")
            except Exception as exc:
                logger.warning("Futures rollover seed failed for %s (%s)", symbol, type(exc).__name__)

    async def _nearest_futures(self, as_of=None) -> list[tuple[str, str, str]]:
        """(token, symbol, underlying) of the nearest-expiry NIFTY / BANKNIFTY
        index future in the synced instrument master; [] on any error."""
        from sqlalchemy import select
        from app.db.models.instrument import Instrument, InstrumentType
        out: list[tuple[str, str, str]] = []
        as_of = as_of or datetime.now(IST).date()
        expiries = {}
        try:
            async with AsyncSessionLocal() as db:
                for name in ("NIFTY", "BANKNIFTY"):
                    row = (await db.execute(
                        select(Instrument).where(
                            Instrument.name == name,
                            Instrument.instrument_type == InstrumentType.FUTIDX,
                            Instrument.exchange == "NFO",
                            Instrument.is_active.is_(True),
                            Instrument.expiry >= as_of,
                        ).order_by(Instrument.expiry, Instrument.token).limit(1)
                    )).scalar_one_or_none()
                    if row is not None:
                        out.append((row.token, row.symbol, name))
                        expiries[row.token] = row.expiry
                    else:
                        logger.warning("No %s index future in the instrument master — "
                                       "ORB volume rule will not be checked", name)
        except Exception as exc:
            logger.warning("Futures lookup failed: %s", exc)
            self._future_expiries = None
            return []
        self._future_expiries = expiries
        return out

    # ── Dynamic subscription management ──────────────────────────────────────

    async def subscribe_tokens(self, exchange: str, tokens: list[str]):
        """Add tokens to live feed at runtime (e.g. when user focuses a strike)."""
        await market_feed.send_subscribe(exchange, tokens)

    async def unsubscribe_tokens(self, exchange: str, tokens: list[str]):
        await market_feed.send_unsubscribe(exchange, tokens)

    # ── On-demand re-seed ─────────────────────────────────────────────────────

    async def reseed_spot_candles(self) -> dict:
        """
        Re-seed spot (NIFTY / BANKNIFTY) candles into Redis from DB.
        Called from the API when the strategy runner is candle-starved after
        a mid-session container restart where the AngelOne historical API 403s.
        Returns a summary of how many candles were loaded for each underlying.
        """
        spot_tokens = [
            (settings.NIFTY_TOKEN,     "NIFTY",     "NSE"),
            (settings.BANKNIFTY_TOKEN, "BANKNIFTY", "NSE"),
        ]
        result = {}
        for s_token, s_name, s_exchange in spot_tokens:
            tick_writer.register_symbol(s_token, s_name)
            try:
                await self._seed_one_token_exchange(s_token, s_name, s_exchange)
                candles = await redis_cache.get_candles(s_token, "ONE_MINUTE", 500)
                result[s_name] = len(candles)
                logger.info("Re-seeded %s: %d candles in Redis", s_name, len(candles))
            except Exception as exc:
                result[s_name] = 0
                logger.warning("Re-seed failed for %s: %s", s_name, exc)
        return result


# App-level singleton
market_manager = MarketManager()
