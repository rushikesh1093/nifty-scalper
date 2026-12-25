"""
AngelOne SmartAPI REST client.

Header reference (from official SmartAPI docs):
  Login endpoint   → X-PrivateKey: <api_key>
  All other calls  → Authorization: Bearer <jwt>
                     X-PrivateKey:  <api_key>
                     X-ClientCode:  <client_id>
                     X-FeedToken:   <feed_token>   (market data calls)
"""
import asyncio
from collections import Counter, deque
import logging
import time
import uuid
import pyotp
import httpx
from datetime import datetime
from typing import Optional

from app.core.config import settings
from .history_store import HistoryDeferred, HistoryRecoveryRequired, HistoryStore, history_key, rolling_delay

logger = logging.getLogger(__name__)

BASE_URL = "https://apiconnect.angelbroking.com"


class HistoryBudget:
    """Local scheduling plus mandatory shared admission for the application client."""

    def __init__(self, clock=time.monotonic, *, store):
        self.store = store
        self.snapshot = (0, 0)
        self.publisher_task = None
        self.next_publish = 0.
        self.clock = clock
        self.lock = asyncio.Lock()
        self.requests = deque()
        self.background = deque()
        self.counts = Counter()
        self.until = 0.
        self.strikes = self.urgent = 0
        self._paused = False

    def delay(self, now, background):
        for queue in (self.requests, self.background):
            while queue and queue[0] <= now - 3600:
                queue.popleft()
        return max(0., self.until - now, rolling_delay(self.requests, self.background, now, background))

    @property
    def paused(self):
        return self._paused

    @paused.setter
    def paused(self, paused):
        """Never block the socket watchdog on Redis. Refresh only stale feed leases."""
        changed = self._paused != paused
        self._paused = paused
        if not self.store or not settings.ANGEL_CLIENT_ID.strip():
            return
        if not changed and (not paused or self.clock() < self.next_publish):
            return
        self.next_publish = self.clock() + 10
        previous = self.publisher_task
        key = history_key(settings.ANGEL_CLIENT_ID)

        async def publish():
            if previous and not previous.done():
                await previous
            try:
                await self.store.pause(key, paused)
            except HistoryDeferred:
                self.counts["pause_publish_failed"] += 1
                logger.warning("Unable to publish historical feed pause")
        self.publisher_task = asyncio.create_task(publish())

    async def submit(self, send, background, *, key=None, research=False, prepare=None):
        if self.store and not key:
            raise HistoryDeferred("Missing historical client identity")
        owner = uuid.uuid4().hex
        deadline = self.clock() + 10
        spacing_retries = 0
        if not background:
            self.urgent += 1
        try:
            while True:
                async with self.lock:
                    now = self.clock()
                    if background and self.paused:
                        self.counts["paused"] += 1
                        raise HistoryDeferred("Market delivery interrupted")
                    wait = 0. if self.store else self.delay(now, background)
                    spacing_only = False
                    if background and self.urgent:
                        wait = max(wait, 1.)
                    if self.store and not wait:
                        try:
                            admission = await self.store.reserve(key, background, owner)
                        except HistoryRecoveryRequired:
                            self.counts["recovery_required"] += 1
                            raise
                        except HistoryDeferred:
                            self.counts["deferred"] += 1
                            raise
                        self.snapshot = admission.minute, admission.hour
                        self.strikes = admission.strikes
                        self.until = self.clock() + admission.cooldown
                        wait = admission.wait
                        spacing_only = admission.spacing_only
                        if research and admission.cooldown > 0:
                            self.counts["deferred"] += 1
                            raise HistoryDeferred(f"History budget unavailable for {admission.cooldown:.1f}s")
                    if wait <= 0:
                        if not self.store:
                            self.requests.append(now)
                            if background:
                                self.background.append(now)
                        self.counts["background" if background else "priority"] += 1
                        try:
                            async with asyncio.timeout(25):
                                if prepare:
                                    await prepare()
                                    if self.store:
                                        await self.store.confirm(key, owner, background)
                                resp = await send()
                            rows = _history_rows(resp)
                        except Exception:
                            self.counts["errors"] += 1
                            if self.store:
                                await self.store.finish(key, owner)
                            raise
                        if rows is None:
                            delay, retry_at = _option_delay(resp, self.strikes)
                            self.strikes += 1
                            self.counts["throttled"] += 1
                            if self.store:
                                delay = await self.store.finish(key, owner, delay=delay, retry_at=retry_at)
                            else:
                                delay = max(delay, retry_at - time.time())
                            self.until = self.clock() + delay
                            raise HistoryDeferred(f"History throttled for {delay:.1f}s")
                        if self.store:
                            await self.store.finish(key, owner, success=True)
                        self.strikes = 0
                        self.counts["success"] += 1
                        return rows
                    # A peer's completion moves the spacing window slightly past
                    # our original deadline. Recheck admission, never replay HTTP.
                    wake = (self.clock() if research else now) + wait
                    if spacing_retries or wait > 10 or wake > deadline + 0.01:
                        if (research and background and spacing_only and spacing_retries < 2
                                and wait <= 10 and wake <= deadline + 1):
                            spacing_retries += 1
                            self.counts["research_spacing_retries"] += 1
                        else:
                            self.counts["deferred"] += 1
                            raise HistoryDeferred(f"History budget unavailable for {wait:.1f}s")
                await asyncio.sleep(wait)
        finally:
            if not background:
                self.urgent -= 1

    def status(self):
        now = self.clock()
        return dict(counts=dict(self.counts), paused=self.paused,
                    cooldown_s=round(max(0., self.until - now), 2),
                    scope="shared_at_last_check" if self.store else "local",
                    last_minute=self.snapshot[0] if self.store else sum(t > now - 60 for t in self.requests),
                    last_hour=self.snapshot[1] if self.store else sum(t > now - 3600 for t in self.requests))


history_budget = HistoryBudget(store=HistoryStore())
OPTION_HISTORY_BACKOFF = (65., 125., 245.)


def _option_delay(resp, attempt):
    from email.utils import parsedate_to_datetime
    delay = OPTION_HISTORY_BACKOFF[min(attempt, len(OPTION_HISTORY_BACKOFF) - 1)]
    value = getattr(resp, "headers", {}).get("Retry-After", "").strip()
    if value.isdigit():
        return max(delay, float(value)), 0.
    if value:
        try:
            return delay, parsedate_to_datetime(value).timestamp()
        except (ValueError, TypeError, OverflowError):
            pass
    return delay, 0.


# Session lifetime. AngelOne sessions last about 8 h; we treat one as expired at
# 7 h, and the session keeper (run_session_keeper) renews an existing session
# once it is 6 h old, checking every 5 min, so it never reaches the 7 h limit.
SESSION_MAX_AGE_S = 7 * 3600
SESSION_RENEW_AGE_S = 6 * 3600
SESSION_CHECK_INTERVAL_S = 300


def _history_rows(resp):
    """None means throttled. Only an explicit successful list can mean no candles."""
    def limited(message):
        return any(s in str(message).lower() for s in
                   ("too many requests", "rate limit", "exceeding access rate"))

    if resp.status_code == 429 or (resp.status_code == 403 and limited(resp.text)):
        return None
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") is not True:
        if limited(data.get("message")):
            return None
        raise ValueError("Unsuccessful historical candle response")
    if not isinstance(data.get("data"), list):
        raise ValueError("Missing historical candle list")
    return data["data"]


_BASE = {
    "Content-Type":       "application/json",
    "Accept":             "application/json",
    "X-UserType":         "USER",
    "X-SourceID":         "WEB",
    "X-ClientLocalIP":    "127.0.0.1",
    "X-ClientPublicIP":   "127.0.0.1",
    "X-MACAddress":       "00:00:00:00:00:00",
}


class AngelSession:
    """Holds live session tokens from an AngelOne login."""

    def __init__(self):
        self.jwt_token:     Optional[str]      = None
        self.refresh_token: Optional[str]      = None
        self.feed_token:    Optional[str]      = None
        self.client_code:   Optional[str]      = None
        self.logged_in_at:  Optional[datetime] = None

    # Headers for every authenticated REST call
    @property
    def auth_headers(self) -> dict:
        return {
            **_BASE,
            "Authorization": f"Bearer {self.jwt_token}",
            "X-PrivateKey":  settings.ANGEL_API_KEY,
            "X-ClientCode":  settings.ANGEL_CLIENT_ID,
            "X-FeedToken":   self.feed_token or "",
        }

    # Headers for the market-data WebSocket (official spec: lowercase keys,
    # jwt WITHOUT the "Bearer " prefix). Built here so credential settings are
    # read in exactly one module (R1.7).
    @property
    def ws_feed_headers(self) -> dict:
        return {
            "Authorization": self.jwt_token or "",
            "x-api-key":     settings.ANGEL_API_KEY,
            "x-client-code": settings.ANGEL_CLIENT_ID,
            "x-feed-token":  self.feed_token or "",
        }

    def age_s(self) -> Optional[float]:
        """Seconds since the tokens were issued; None when there is no session."""
        if not self.jwt_token or not self.logged_in_at:
            return None
        return (datetime.now() - self.logged_in_at).total_seconds()

    def is_valid(self) -> bool:
        age = self.age_s()
        return age is not None and age < SESSION_MAX_AGE_S

    def needs_renewal(self) -> bool:
        """True when a session exists and is old enough for the keeper to renew."""
        age = self.age_s()
        return age is not None and age >= SESSION_RENEW_AGE_S


def set_credentials(api_key: str, client_id: str, password: str, totp_secret: str) -> None:
    """Runtime credential override (POST /auth/login). Values are held in-process only."""
    settings.ANGEL_API_KEY = api_key
    settings.ANGEL_CLIENT_ID = client_id
    settings.ANGEL_PASSWORD = password
    settings.ANGEL_TOTP_SECRET = totp_secret


# App-level session singleton.
# NOTE: This is intentionally a module-level singleton shared by all AngelClient
# instances (there should only ever be one).  It is NOT thread/task-safe to create
# multiple AngelClient objects simultaneously — doing so in tests should use mocking
# rather than instantiation.
_session = AngelSession()


class AngelClient:
    """Async wrapper around AngelOne SmartAPI."""

    def __init__(self, *, history_redis=None):
        self._history = (HistoryBudget(store=HistoryStore(lambda: history_redis))
                         if history_redis is not None else None)
        self._http: Optional[httpx.AsyncClient] = None

    async def _client(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                base_url=BASE_URL,
                timeout=httpx.Timeout(15.0),
                headers=_BASE,
            )
        return self._http

    # ─────────────────────────────────────────────────────────────────────────
    # Auth
    # ─────────────────────────────────────────────────────────────────────────

    async def login(self) -> AngelSession:
        """
        Login with client_id + password + TOTP.
        AngelOne login endpoint requires X-PrivateKey (= API key).
        """
        totp = pyotp.TOTP(settings.ANGEL_TOTP_SECRET).now()
        payload = {
            "clientcode": settings.ANGEL_CLIENT_ID,
            "password":   settings.ANGEL_PASSWORD,
            "totp":       totp,
            "state":      "STATE_VARIABLE",
        }
        login_headers = {
            **_BASE,
            "X-PrivateKey": settings.ANGEL_API_KEY,
        }

        http = await self._client()
        resp = await http.post(
            "/rest/auth/angelbroking/user/v1/loginByPassword",
            json=payload,
            headers=login_headers,
        )

        # Always read the body — 400 responses have useful error messages
        try:
            data = resp.json()
        except Exception:
            resp.raise_for_status()
            return _session

        if resp.status_code != 200 or not data.get("status"):
            raise RuntimeError(
                f"AngelOne login failed [{resp.status_code}]: "
                f"{data.get('message', 'unknown error')} | "
                f"errorCode={data.get('errorCode')}"
            )

        d = data["data"]
        _session.jwt_token     = d["jwtToken"]
        _session.refresh_token = d["refreshToken"]
        _session.feed_token    = d["feedToken"]
        _session.client_code   = settings.ANGEL_CLIENT_ID
        _session.logged_in_at  = datetime.now()

        logger.info("✅ AngelOne login OK")   # credential values are never logged (R1.7)
        await self._persist_to_redis()        # every new session is cached, in one format
        return _session

    async def refresh_tokens(self) -> AngelSession:
        """Refresh JWT using the refresh token."""
        http = await self._client()
        resp = await http.post(
            "/rest/auth/angelbroking/jwt/v1/generateTokens",
            json={"refreshToken": _session.refresh_token},
            headers={**_BASE, "X-PrivateKey": settings.ANGEL_API_KEY,
                     "Authorization": f"Bearer {_session.jwt_token}"},
        )
        try:
            data = resp.json()
        except Exception:
            logger.warning("Token refresh parse error — re-logging in")
            return await self.login()

        if not data.get("status"):
            logger.warning("Token refresh failed — re-logging in: %s", data.get("message"))
            return await self.login()

        _session.jwt_token     = data["data"]["jwtToken"]
        _session.refresh_token = data["data"]["refreshToken"]
        if data["data"].get("feedToken"):
            _session.feed_token = data["data"]["feedToken"]
        _session.logged_in_at  = datetime.now()
        logger.info("AngelOne tokens refreshed.")
        await self._persist_to_redis()
        return _session

    async def session_works(self) -> bool:
        """True when AngelOne accepts the current JWT (one getProfile call).

        Age alone cannot tell: a login elsewhere (another script, or the AngelOne
        web/app) can invalidate a token that is still young. Network errors
        propagate; the caller decides."""
        if not _session.jwt_token:
            return False
        http = await self._client()
        resp = await http.get("/rest/secure/angelbroking/user/v1/getProfile",
                              headers=_session.auth_headers)
        try:
            data = resp.json()
        except Exception:
            return False
        return resp.status_code == 200 and bool(data.get("status"))

    async def resume_or_login(self) -> AngelSession:
        """Startup: reuse the session cached in Redis when it is still valid and
        AngelOne still accepts it; otherwise log in. A restart therefore costs no
        login while the cached session works, and still fixes a dead session."""
        try:
            if (await self._restore_from_redis() and _session.is_valid()
                    and await self.session_works()):
                logger.info("AngelOne session reused from Redis (%.1f h old).",
                            (_session.age_s() or 0) / 3600)
                return _session
        except Exception as exc:
            logger.warning("Cached AngelOne session could not be checked (%s); logging in.", exc)
        return await self.login()

    async def keep_alive(self) -> bool:
        """Renew an existing session once it is older than SESSION_RENEW_AGE_S.

        It never creates the first session: startup and the feed log in, and a
        keeper that retried a failing login every few minutes could get the
        account locked. Uses the refresh token when there is one (refresh_tokens
        itself falls back to a full login when AngelOne refuses it), otherwise a
        TOTP login. Returns True when it renewed, False when there was nothing to
        do. Raises when neither works (network down, bad credentials)."""
        if not _session.needs_renewal():
            return False
        if _session.refresh_token:
            try:
                await self.refresh_tokens()
            except Exception as exc:
                logger.warning("AngelOne token refresh failed (%s); logging in again.", exc)
                await self.login()
        else:
            await self.login()
        return True

    async def run_session_keeper(self, interval_s: float = SESSION_CHECK_INTERVAL_S):
        """Check the session every *interval_s* (first check immediately) and renew
        it before it goes stale. Runs until cancelled. A failure is logged, alerted
        (throttled) and retried at the next check."""
        from app.core.alerts import alert, CRITICAL, INFO, WARNING
        failures = 0
        while True:
            try:
                if await self.keep_alive():
                    logger.info("AngelOne session renewed by the session keeper.")
                if failures:
                    alert("session_ok", f"AngelOne session renewed after {failures} "
                          f"failed attempt(s)", level=INFO)
                failures = 0
            except Exception as exc:
                failures += 1
                logger.error("AngelOne session renewal failed (attempt %d): %s", failures, exc)
                alert("session_renew_failed",
                      f"AngelOne session renewal failed ({str(exc)[:120]}); "
                      f"retrying every {int(interval_s)}s",
                      level=CRITICAL if failures >= 3 else WARNING, throttle_s=1800)
            await asyncio.sleep(interval_s)

    async def ensure_logged_in(self) -> AngelSession:
        """
        Ensure a live session — in order:
          1. Already valid in memory → return immediately
          2. Try restore from Redis (survives server restarts)
          3. Try refresh with existing refresh token
          4. Full re-login with TOTP
        """
        if _session.is_valid():
            return _session

        # Try restore from Redis before doing a full login
        restored = await self._restore_from_redis()
        if restored and _session.is_valid():
            logger.info("AngelOne session restored from Redis cache.")
            return _session

        if _session.refresh_token:
            try:
                await self.refresh_tokens()      # persists to Redis itself
                return _session
            except Exception as e:
                logger.warning("Token refresh failed (%s) — re-logging in.", e)

        await self.login()                       # persists to Redis itself
        return _session

    async def _persist_to_redis(self):
        """Save current session tokens to Redis so they survive restarts."""
        try:
            from app.services.cache.redis_client import redis_cache
            import json
            if not redis_cache._redis:
                return
            data = {
                "jwt_token":     _session.jwt_token,
                "refresh_token": _session.refresh_token,
                "feed_token":    _session.feed_token,
                "client_code":   _session.client_code,
                "logged_in_at":  _session.logged_in_at.isoformat() if _session.logged_in_at else None,
            }
            await redis_cache._redis.setex("session:angel", 8 * 3600, json.dumps(data))
            logger.debug("AngelOne session persisted to Redis.")
        except Exception as e:
            logger.debug("Could not persist session to Redis: %s", e)

    async def _restore_from_redis(self) -> bool:
        """Try to load session tokens from Redis. Returns True if restored."""
        try:
            from app.services.cache.redis_client import redis_cache
            import json
            from datetime import datetime
            if not redis_cache._redis:
                return False
            raw = await redis_cache._redis.get("session:angel")
            if not raw:
                return False
            data = json.loads(raw)
            if not data.get("jwt_token"):
                return False
            ts = data.get("logged_in_at")
            cached_at = datetime.fromisoformat(ts) if ts else None
            # The tokens in memory may be newer than the cached copy (a login whose
            # Redis write failed, or another process wrote earlier): never go back.
            if _session.jwt_token and _session.logged_in_at and (
                    cached_at is None or cached_at <= _session.logged_in_at):
                return False
            _session.jwt_token     = data["jwt_token"]
            _session.refresh_token = data.get("refresh_token")
            _session.feed_token    = data.get("feed_token")
            _session.client_code   = data.get("client_code")
            _session.logged_in_at  = cached_at
            return True
        except Exception as e:
            logger.debug("Could not restore session from Redis: %s", e)
            return False

    async def logout(self):
        if not _session.jwt_token:
            return
        http = await self._client()
        try:
            await http.post(
                "/rest/secure/angelbroking/user/v1/logout",
                json={"clientcode": settings.ANGEL_CLIENT_ID},
                headers=_session.auth_headers,
            )
        except Exception:
            pass
        _session.jwt_token = _session.refresh_token = _session.feed_token = None
        try:
            from app.services.cache.redis_client import redis_cache
            if redis_cache._redis:
                await redis_cache._redis.delete("session:angel")
        except Exception:
            pass
        logger.info("AngelOne logged out.")

    # ─────────────────────────────────────────────────────────────────────────
    # Instruments
    # ─────────────────────────────────────────────────────────────────────────

    async def get_instrument_dump(self) -> list[dict]:
        """Download full AngelOne scrip master (~100k instruments). No auth needed."""
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.get(settings.INSTRUMENT_DUMP_URL)
            resp.raise_for_status()
            return resp.json()

    async def search_scrip(self, exchange: str, search_text: str) -> list[dict]:
        await self.ensure_logged_in()
        http = await self._client()
        resp = await http.post(
            "/rest/secure/angelbroking/order/v1/searchScrip",
            json={"exchange": exchange, "searchscrip": search_text},
            headers=_session.auth_headers,
        )
        resp.raise_for_status()
        return resp.json().get("data", []) or []

    # ─────────────────────────────────────────────────────────────────────────
    # Market data
    # ─────────────────────────────────────────────────────────────────────────

    async def get_candle_data(
        self,
        exchange: str,
        symbol_token: str,
        interval: str,
        from_date: str,
        to_date: str,
        *, option_chart: bool = False, option_repair: bool = False,
        research: bool = False,
    ) -> list[list]:
        """
        Fetch historical OHLC candles.
        interval: ONE_MINUTE | THREE_MINUTE | FIVE_MINUTE | TEN_MINUTE |
                  FIFTEEN_MINUTE | THIRTY_MINUTE | ONE_HOUR | ONE_DAY
        from_date / to_date: "YYYY-MM-DD HH:MM"
        Returns: [[timestamp, open, high, low, close, volume], ...]
        """
        budget = self._history or history_budget
        key = history_key(settings.ANGEL_CLIENT_ID) if budget.store else None
        body = {"exchange": exchange, "symboltoken": symbol_token, "interval": interval,
                "fromdate": from_date, "todate": to_date}
        purpose = "research" if research else "chart" if option_chart else "option_repair" if option_repair else "anchor"
        start = time.monotonic()
        status = "not_sent"

        async def prepare():
            nonlocal http
            await self.ensure_logged_in()
            http = await self._client()

        http = None

        async def send():
            nonlocal status
            headers = _session.auth_headers
            if key and (history_key(headers["X-ClientCode"]) != key or history_key(_session.client_code) != key):
                raise HistoryDeferred("Historical session identity changed")
            status = "transport_error"
            resp = await http.post("/rest/secure/angelbroking/historical/v1/getCandleData",
                                   json=body, headers=headers)
            status = resp.status_code
            return resp

        outcome = "error"
        try:
            rows = await budget.submit(send, option_chart or option_repair or research,
                                       key=key, research=research, prepare=prepare)
            outcome = "success"
            return rows
        except HistoryDeferred as exc:
            outcome = str(exc)
            raise
        finally:
            logger.info("getCandleData %s %s %s %s..%s HTTP=%s result=%s elapsed=%.3fs",
                        purpose, exchange, symbol_token, from_date, to_date, status, outcome,
                        time.monotonic() - start)

    async def get_ltp(self, exchange: str, symbol_token: str, trading_symbol: str = "") -> dict:
        """LTP for a single symbol (REST fallback when WebSocket is down)."""
        await self.ensure_logged_in()
        http = await self._client()
        resp = await http.post(
            "/rest/secure/angelbroking/market/v1/quote/",
            json={"mode": "LTP", "exchangeTokens": {exchange: [symbol_token]}},
            headers=_session.auth_headers,
        )
        resp.raise_for_status()
        fetched = resp.json().get("data", {}).get("fetched", [])
        return fetched[0] if fetched else {}

    async def get_full_quote(self, exchange: str, tokens: list[str]) -> list[dict]:
        """Full market depth for up to 50 tokens."""
        await self.ensure_logged_in()
        http = await self._client()
        resp = await http.post(
            "/rest/secure/angelbroking/market/v1/quote/",
            json={"mode": "FULL", "exchangeTokens": {exchange: tokens}},
            headers=_session.auth_headers,
        )
        resp.raise_for_status()
        return resp.json().get("data", {}).get("fetched", []) or []

    # ─────────────────────────────────────────────────────────────────────────
    # Orders — PAPER TRADING ONLY (design §13, R1.2)
    #
    # This client has NO order-placing, order-modifying or order-cancelling
    # method. They were deleted rather than guarded: a guard is a thing that
    # can be mis-set. tests/test_paper_only_guard.py fails if one reappears.
    #
    # Three read-only methods remain on AngelOne's `order/v1` path, because
    # AngelOne groups them there even though none of them places anything:
    #   search_scrip    -> order/v1/searchScrip   (instrument/token lookup)
    #   get_order_book  -> order/v1/getOrderBook  (empty for a paper account)
    #   get_positions   -> order/v1/getPosition   (operator reconciliation)
    # They are the only entries of ALLOWED_ORDER_PATHS in the guard test. That
    # allowlist is not a loophole: any new order/v1 path fails the suite until
    # it is deliberately added there, and broker paths may appear in no module
    # other than this one.
    # ─────────────────────────────────────────────────────────────────────────

    async def get_order_book(self) -> list[dict]:
        await self.ensure_logged_in()
        http = await self._client()
        resp = await http.get(
            "/rest/secure/angelbroking/order/v1/getOrderBook",
            headers=_session.auth_headers,
        )
        resp.raise_for_status()
        return resp.json().get("data", []) or []

    async def get_positions(self) -> list[dict]:
        await self.ensure_logged_in()
        http = await self._client()
        resp = await http.get(
            "/rest/secure/angelbroking/order/v1/getPosition",
            headers=_session.auth_headers,
        )
        resp.raise_for_status()
        return resp.json().get("data", []) or []

    async def get_funds(self) -> dict:
        await self.ensure_logged_in()
        http = await self._client()
        resp = await http.get(
            "/rest/secure/angelbroking/user/v1/getRMS",
            headers=_session.auth_headers,
        )
        resp.raise_for_status()
        return resp.json().get("data", {}) or {}

    async def close(self):
        if self._http and not self._http.is_closed:
            await self._http.aclose()


# Singletons
angel_client = AngelClient()


async def get_angel_client() -> AngelClient:
    """FastAPI dependency injection."""
    return angel_client

