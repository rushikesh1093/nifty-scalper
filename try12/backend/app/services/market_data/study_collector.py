"""
Market Study Data Collector.
Runs during the 20-22 day observation period.
  - Every 5 minutes: captures intraday feature snapshot
  - Every 5 minutes: builds the option chain from the feed's ticks → Redis + DB (IV implied)
  - EOD: builds daily summary (OI, PCR, VIX, max pain, OHLC)
"""
import asyncio
import logging
import math
from datetime import datetime, date, time as dtime, timedelta, timezone
from typing import Optional

import httpx

from app.db.base import AsyncSessionLocal
from app.db.models.market_study import IntradayMarketFeature, MarketDailySnapshot, VIXData
from app.services.cache.redis_client import redis_cache
from app.strategies.indicators import compute_all, cpr
from app.core.config import settings
from app.runtime.context import now_utc, trading_day
from app.services.market_data import chain_snapshots as cs
from app.services.trading import session_times
from app.services.market_data import study_inputs as inputs
from sqlalchemy.exc import MultipleResultsFound


def fresh_price(tick, token, now):
    return inputs.price(tick, token, now)[0]


def study_iv(inst, tick, spot, expiry, now):
    """Percent IV from the same contract and pricing model as the chain."""
    if not spot or inst is None or inst.expiry != expiry or not fresh_price(tick, inst.token, now):
        return None
    close = datetime.combine(expiry, dtime(15, 30), tzinfo=session_times.IST)
    try:
        bid, ask = (float(tick.get(k) or 0) for k in ("best_bid", "best_ask"))
        if not math.isfinite(bid + ask) or min(bid, ask) < 0 or 0 < ask < bid:
            return None
        rows = cs.chain_from_ticks([inst], {str(inst.token): tick}, spot, close, now)
        if rows and math.isfinite(rows[0]["iv"]) and rows[0]["iv"] > 0:
            return rows[0]["iv"]
    except (ValueError, TypeError, OverflowError, ArithmeticError):
        pass
    return None


def closing_metrics(feature, day, strike):
    result = {}
    close = datetime.combine(day, dtime(15, 30), tzinfo=session_times.IST)
    if not feature or not close - timedelta(minutes=5) <= feature.snapshot_time <= close:
        return result
    if feature.vix_snapshot and 0 < feature.vix_snapshot < math.inf:
        result["india_vix"] = feature.vix_snapshot
    if feature.atm_strike == strike and getattr(feature, "pcr_oi", None) is not None:
        result["pcr_oi"] = feature.pcr_oi
    legs = feature.atm_ce_iv, feature.atm_pe_iv
    if feature.atm_strike == strike and all(x and 0 < x < math.inf for x in legs):
        result["atm_iv"] = sum(legs) / 2
    return result

logger = logging.getLogger(__name__)

SNAPSHOT_INTERVAL      = 300    # 5 minutes in seconds
OPTION_CHAIN_INTERVAL  = 300    # refresh the option chain every 5 minutes
CHAIN_STRIKE_RADIUS    = 10     # strikes each side of ATM (the feed subscribes the same)
VIX_TOKEN              = settings.VIX_TOKEN  # India VIX token (centralised in config)


class StudyCollector:

    def __init__(self, chain_source=None):
        self.iv_status = {}
        self._running            = False
        # Option-chain source: async (name, expiry_str, strike_str) -> raw chain.
        # None = built from the live feed's ticks (chain_snapshots.chain_from_ticks).
        self._chain_source       = chain_source
        self._chain_fail_streak  = 0     # consecutive intervals with a failing underlying
        self._chain_lock:       Optional[asyncio.Lock] = None
        self._snap_task:        Optional[asyncio.Task] = None
        self._eod_task:         Optional[asyncio.Task] = None
        self._chain_task:       Optional[asyncio.Task] = None
        # Track prev OI for change calculation
        self._previous_oi = {}  # (underlying, side) -> (session, contract, OI)

    async def start(self):
        self._running = True
        self._snap_task  = asyncio.create_task(self._snapshot_loop())
        self._eod_task   = asyncio.create_task(self._eod_loop())
        self._chain_task = asyncio.create_task(self._option_chain_loop())
        # If the backend restarted after 15:35 IST, the EOD window was missed.
        # Catch up immediately so today's summary isn't lost.
        asyncio.create_task(self._catchup_eod())
        # Seed option chains immediately on startup (don't wait 5 minutes for first IV)
        asyncio.create_task(self._refresh_all_option_chains())
        logger.info("StudyCollector started.")

    async def _catchup_eod(self):
        """
        Run once at startup: if it's already past 15:35 IST and today's
        daily summary is missing, save it now rather than waiting for tomorrow.
        """
        try:
            ist = datetime.now(timezone(timedelta(hours=5, minutes=30)))
            if not (ist.hour > 15 or (ist.hour == 15 and ist.minute >= 35)):
                return  # Not past EOD time yet, normal loop will handle it
            today = date.today()
            async with AsyncSessionLocal() as db:
                for underlying in ["NIFTY", "BANKNIFTY"]:
                    from sqlalchemy import select as sa_select
                    from app.db.models.market_study import MarketDailySnapshot as MDS
                    exists = await db.execute(
                        sa_select(MDS.id).where(
                            MDS.date == today,
                            MDS.underlying == underlying,
                            MDS.close.isnot(None),
                        ).limit(1)
                    )
                    if not exists.scalar_one_or_none():
                        logger.info("Catch-up: saving missing EOD summary for %s %s", underlying, today)
                        await self._save_daily_summary(underlying)
            await self._fetch_vix()
        except Exception as exc:
            logger.error("EOD catch-up error: %s", exc, exc_info=True)

    async def stop(self):
        self._running = False
        for t in [self._snap_task, self._eod_task, self._chain_task]:
            if t: t.cancel()

    # ── Intraday snapshot loop ────────────────────────────────────────────────

    async def _snapshot_loop(self):
        while self._running:
            try:
                ist      = datetime.now(timezone(timedelta(hours=5, minutes=30)))
                ist_mins = ist.hour * 60 + ist.minute

                # Only during market hours 9:15 – 15:30, Monday to Friday
                if ist.weekday() < 5 and 9 * 60 + 15 <= ist_mins <= 15 * 60 + 30:
                    for underlying in ["NIFTY", "BANKNIFTY"]:
                        await self._take_snapshot(underlying)
                else:
                    logger.debug("StudyCollector: outside market hours, sleeping")

                await asyncio.sleep(SNAPSHOT_INTERVAL)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Snapshot error: %s", e, exc_info=True)
                await asyncio.sleep(30)

    async def _atm_contracts(self, underlying, strike):
        from sqlalchemy import select
        from app.db.models.instrument import Instrument, InstrumentType, OptionType
        from app.services.broker.instrument_sync import get_active_expiries

        async with AsyncSessionLocal() as db:
            expiries = await get_active_expiries(db, underlying, as_of=trading_day())
            if not expiries:
                return None, {}
            expiry = expiries[0]
            contracts = {}
            for side in (OptionType.CE, OptionType.PE):
                result = await db.execute(select(Instrument).where(
                    Instrument.name == underlying, Instrument.instrument_type == InstrumentType.OPTIDX,
                    Instrument.option_type == side, Instrument.expiry == expiry,
                    Instrument.strike == strike, Instrument.exchange == "NFO",
                    Instrument.is_active == True,
                ))
                try:
                    contracts[side.value] = result.scalar_one_or_none()
                except MultipleResultsFound:
                    # No arbitrary LIMIT 1 in the presence of conflicting identities.
                    continue
            return expiry, contracts

    async def _take_snapshot(self, underlying: str):
        try:
            spot_token = {"NIFTY": settings.NIFTY_TOKEN, "BANKNIFTY": settings.BANKNIFTY_TOKEN}[underlying]
            spot_tick = await redis_cache.get_tick(spot_token)
            spot, reason = inputs.price(spot_tick, spot_token, datetime.now(timezone.utc),
                                        exchange="NSE", name=underlying)
            errors = {}
            candles, contracts, ticks = [], {}, {}
            expiry = strike = None
            if spot is not None:
                step = 50 if underlying == "NIFTY" else 100
                strike = round(spot / step) * step
                candles = await redis_cache.get_candles(spot_token, "ONE_MINUTE", 200)
                expiry, contracts = await self._atm_contracts(underlying, strike)
                for side, inst in contracts.items():
                    if inst is not None:
                        ticks[side] = await redis_cache.get_tick(inst.token)

            vix_tick = await redis_cache.get_tick(VIX_TOKEN)
            # Validate every quote against the same instant, after the last await.
            observed = datetime.now(timezone.utc)
            if spot is not None:
                spot, reason = inputs.price(spot_tick, spot_token, observed,
                                            exchange="NSE", name=underlying)
            vix, vix_error = inputs.price(vix_tick, VIX_TOKEN, observed, exchange="NSE")
            if vix_error:
                errors["vix"] = vix_error
            if reason:
                errors["spot"] = reason
                strike = expiry = None
            elif not expiry:
                errors["atm"] = "missing_expiry"

            feature = IntradayMarketFeature(snapshot_time=observed, underlying=underlying,
                                            spot_ltp=spot, atm_strike=strike, vix_snapshot=vix)
            if spot is not None:
                self._spot_features(feature, candles, spot_token, observed, errors)

            oi, baselines = {}, {}
            if expiry:
                for side in ("CE", "PE"):
                    if side not in contracts:
                        errors[side.lower()] = "ambiguous_contract"
                        continue
                    inst, tick = contracts[side], ticks.get(side)
                    ltp, interest, volume, spread = inputs.leg_values(
                        inst, tick, underlying, side, strike, expiry, observed, errors)
                    if ltp is None:
                        continue
                    leg = side.lower()
                    # Invalid optional counts must not suppress an independent valid IV.
                    iv = study_iv(inst, dict(tick, volume=volume, oi=interest), spot, expiry, observed)
                    if iv is None:
                        errors[leg + "_iv"] = "invalid_book_or_no_implied_volatility"
                    setattr(feature, f"atm_{leg}_ltp", ltp)
                    setattr(feature, f"atm_{leg}_iv", iv)
                    setattr(feature, f"atm_{leg}_spread", spread)
                    setattr(feature, f"atm_{leg}_volume", volume or None)
                    if interest is not None:
                        oi[side] = interest
                        identity = (observed.astimezone(session_times.IST).date(), expiry, strike, str(inst.token))
                        previous = self._previous_oi.get((underlying, side))
                        delta = interest - previous[1] if previous and previous[0] == identity else 0
                        setattr(feature, f"{leg}_oi_change", delta)
                        baselines[side] = (identity, interest)
                if feature.atm_ce_ltp is not None and feature.atm_pe_ltp is not None:
                    feature.atm_straddle_val = round(feature.atm_ce_ltp + feature.atm_pe_ltp, 2)
                else:
                    errors["straddle"] = "missing_valid_leg"
                if oi.get("CE") and "PE" in oi:
                    feature.pcr_oi = round(oi["PE"] / oi["CE"], 3)
                else:
                    errors["pcr"] = "missing_oi_or_zero_denominator"

            quality = dict(expiry=str(expiry) if expiry else None, unavailable=errors,
                           max_age_s=inputs.MAX_AGE_S)
            feature.chain_snapshot = {"study_quality": quality}
            async with AsyncSessionLocal() as db:
                db.add(feature)
                await db.commit()

            # Never bridge a missing observation, strike roll or expiry change.
            for side in ("CE", "PE"):
                self._previous_oi[underlying, side] = baselines.get(side)
            complete = feature.atm_ce_iv is not None and feature.atm_pe_iv is not None
            self.iv_status[underlying] = dict(
                at=observed.isoformat(), strike=strike, **quality,
                state="invalid_spot" if reason else "complete" if complete else "missing_iv",
                ce_available=feature.atm_ce_iv is not None, pe_available=feature.atm_pe_iv is not None,
                vix_available=vix is not None)
        except Exception as e:
            for side in ("CE", "PE"):
                self._previous_oi.pop((underlying, side), None)
            self.iv_status[underlying] = dict(at=datetime.now(timezone.utc).isoformat(),
                                              state="error", error=type(e).__name__)
            logger.error("Snapshot error for %s: %s", underlying, e, exc_info=True)

    @staticmethod
    def _spot_features(feature, candles, token, now, errors):
        for minutes in (5, 15):
            window = candles[-minutes:]
            error = inputs.candle_error(window, token, now, same_day=True)
            if error or len(window) < minutes:
                errors[f"return_{minutes}m"] = error or "insufficient_session_history"
                continue
            ref = float(window[0]["close"])
            setattr(feature, f"spot_{minutes}m_return", round((feature.spot_ltp - ref) / ref * 100, 3))
        error = inputs.candle_error(candles, token, now)
        if error or len(candles) <= 25:
            errors["indicators"] = error or "insufficient_history"
            return
        ind = compute_all([{k: float(c.get(k, 0)) for k in ("open", "high", "low", "close", "volume")}
                           for c in candles])
        for key in ("vwap", "ema9", "ema21", "supertrend", "bb_upper", "bb_lower", "bb_mid",
                    "orb_high", "orb_low", "orb_broken"):
            setattr(feature, key, ind.get(key))
        feature.rsi14 = ind.get("rsi")
        if ind.get("supertrend_dir") is not None:
            feature.supertrend_dir = "UP" if ind["supertrend_dir"] == 1 else "DOWN"
        if feature.vwap:
            feature.spot_vs_vwap_pct = round((feature.spot_ltp - feature.vwap) / feature.vwap * 100, 3)

    async def _option_chain_loop(self):
        """
        Every 5 minutes during market hours, fetch the AngelOne option chain REST
        snapshot for NIFTY and BANKNIFTY, write it to Redis and persist it to
        option_chain_snapshots (the replay engine's chain/mark source).

        This is the ONLY source of IV data in the system — the WebSocket binary
        feed does not carry IV.  Without this loop:
          - IVCrushStrategy always sees atm_iv=0 and never fires
          - OptionSelector delta scoring uses fallback iv=20% for all strikes
          - strategy_runner._inject_oi_iv() always gets chain_iv={}

        The REST option chain also provides per-strike OI, bid/ask, and Greeks
        which improve option selector scoring quality.
        """
        while self._running:
            try:
                ist      = datetime.now(timezone(timedelta(hours=5, minutes=30)))
                ist_mins = ist.hour * 60 + ist.minute

                # Only during market hours 9:15 – 15:30
                if 9 * 60 + 15 <= ist_mins <= 15 * 60 + 30:
                    await self._refresh_all_option_chains()
                else:
                    logger.debug("OptionChainLoop: outside market hours, sleeping")

                await asyncio.sleep(OPTION_CHAIN_INTERVAL)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Option chain loop error: %s", e, exc_info=True)
                await asyncio.sleep(60)

    async def _refresh_all_option_chains(self):
        """
        Fetch, cache and persist option chains for both underlyings. Never raises.

        Logging per call (one call per 300 s interval): exactly one WARNING when
        any underlying failed, e.g.
          option-chain snapshot: NIFTY=EMPTY_BODY BANKNIFTY=EMPTY_BODY
          (consecutive failing intervals: 3); next attempt in 300 s
        per-underlying failure detail at DEBUG, one INFO on the first fully
        successful interval after failures, and one INFO per successful
        underlying with strikes and rows written.
        """
        if self._chain_lock is None:
            self._chain_lock = asyncio.Lock()
        # The startup seed and the loop's first pass run concurrently; serialise
        # them so the bucket check-then-insert in persist_chain_snapshot holds.
        async with self._chain_lock:
            try:
                now = now_utc()
            except Exception:
                now = datetime.now(timezone.utc)
            outcomes = []
            for underlying in ["NIFTY", "BANKNIFTY"]:
                try:
                    outcomes.append(await self._fetch_option_chain(underlying, now=now))
                except Exception as e:      # belt: _fetch_option_chain does not raise
                    outcomes.append(cs.ChainFetchOutcome(underlying, cs.ERROR, repr(e)))

            failed = [o for o in outcomes if o.failed]
            for o in failed:
                logger.debug("option-chain snapshot %s: %s %s", o.underlying, o.status, o.detail)
            if failed:
                self._chain_fail_streak += 1
                logger.warning(
                    "option-chain snapshot: %s (consecutive failing intervals: %d); "
                    "next attempt in %d s",
                    " ".join(f"{o.underlying}={o.status}" for o in outcomes),
                    self._chain_fail_streak, OPTION_CHAIN_INTERVAL,
                )
            elif self._chain_fail_streak:
                logger.info("option-chain snapshot recovered after %d failing intervals",
                            self._chain_fail_streak)
                self._chain_fail_streak = 0
            for o in outcomes:
                if not o.failed:
                    logger.info("Option chain cached: %s %s strikes=%d rows_written=%d%s",
                                o.underlying, o.detail, o.strikes, o.rows_written,
                                " (out of session: Redis only)"
                                if o.status == cs.OUT_OF_SESSION else "")
            return outcomes

    async def _fetch_option_chain(self, underlying: str,
                                  now: Optional[datetime] = None) -> cs.ChainFetchOutcome:
        """
        Build the option chain for the nearest expiry (from the feed's ticks, or
        the injected source),
        write it to Redis via redis_cache.set_option_chain() and, during market
        hours, persist it to option_chain_snapshots (one set per 300 s bucket).
        Never raises: every failure is returned as a ChainFetchOutcome status.

        Builds the chain dict in the same format consumed by:
          - strategy_runner._inject_oi_iv()  (reads chain["strikes"][*]["iv"])
          - option_selector._build_candidates()  (reads chain["strikes"][*]["token"/"iv"])
          - market.py GET /option-chain/{underlying}  (reads chain_snap["strikes"])

        Format written:
          {
            "underlying": "NIFTY",
            "expiry": "2024-09-26",
            "spot": 24500.0,
            "strikes": [
              {
                "token": "12345",
                "strike": 24500.0,
                "option_type": "CE",
                "ltp": 150.0,
                "bid": 149.5,
                "ask": 150.5,
                "oi": 500000,
                "volume": 12000,
                "iv": 18.5,    ← percentage form (18.5 = 18.5%)
              },
              ...
            ]
          }
        """
        from app.services.broker.instrument_sync import get_active_expiries, get_option_tokens

        Outcome = cs.ChainFetchOutcome
        if now is None:
            try:
                now = now_utc()
            except Exception:
                now = datetime.now(timezone.utc)

        # Get nearest expiry from DB
        try:
            async with AsyncSessionLocal() as db:
                expiries = await get_active_expiries(
                    db, underlying, as_of=session_times.trading_day(now))
        except Exception as exc:
            return Outcome(underlying, cs.DB_ERROR, f"expiry lookup: {exc!r}")
        if not expiries:
            return Outcome(underlying, cs.NO_EXPIRY, "no active expiry")
        expiry = expiries[0]

        # Get current spot LTP for ATM calculation
        spot_token = settings.NIFTY_TOKEN if underlying == "NIFTY" else settings.BANKNIFTY_TOKEN
        try:
            spot_ltp = await redis_cache.get_ltp(spot_token) or 0.0
        except Exception as exc:
            logger.debug("_fetch_option_chain: spot LTP read failed for %s: %s", underlying, exc)
            spot_ltp = 0.0

        # ATM strike
        step    = 50 if underlying == "NIFTY" else 100
        atm     = round(spot_ltp / step) * step if spot_ltp else 0

        if self._chain_source is None:
            # Built from the live feed's ticks of the subscribed strikes, IV implied
            # from their prices. (The REST "optionChain" endpoint this used to call
            # is not part of AngelOne's API: every call returned an empty body.)
            if not spot_ltp or not atm:
                return Outcome(underlying, cs.NO_SPOT, f"expiry={expiry}: no spot LTP")
            try:
                async with AsyncSessionLocal() as db:
                    insts = await get_option_tokens(
                        db, underlying, expiry,
                        (atm - CHAIN_STRIKE_RADIUS * step, atm + CHAIN_STRIKE_RADIUS * step))
                ticks = {str(i.token): await redis_cache.get_tick(str(i.token)) for i in insts}
            except Exception as exc:
                return Outcome(underlying, cs.DB_ERROR, f"chain from ticks: {exc!r}")
            close = datetime.combine(expiry, dtime(15, 30), tzinfo=session_times.IST)
            strikes_out = cs.chain_from_ticks(insts, ticks, spot_ltp, close, now)
            if not strikes_out:
                return Outcome(underlying, cs.NO_TICKS,
                               f"expiry={expiry}: no fresh tick for {len(insts)} options")
        else:
            # An injected REST-shaped source (tests, or a future broker endpoint)
            try:
                expiry_str   = expiry.strftime("%d-%b-%Y").upper()  # e.g. "26-SEP-2024"
                strike_param = str(int(atm)) if atm else "0"
                raw_chain    = await self._chain_source(underlying, expiry_str, strike_param)
            except Exception as exc:
                return Outcome(underlying, cs.classify_fetch_error(exc),
                               f"expiry={expiry}: {type(exc).__name__}: {exc}")

            try:
                strikes_out = cs.normalise_chain(raw_chain)
            except Exception as exc:
                return Outcome(underlying, cs.UNPARSEABLE, f"normalise failed: {exc!r}")
            if not strikes_out:
                return Outcome(
                    underlying, cs.UNPARSEABLE,
                    "no parseable strikes; keys=%s" % (
                        list(raw_chain.keys()) if isinstance(raw_chain, dict) else type(raw_chain)),
                )

        chain_doc = {
            "underlying": underlying,
            "expiry":     str(expiry),
            "spot":       spot_ltp,
            "strikes":    strikes_out,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            await redis_cache.set_option_chain(underlying, str(expiry), chain_doc)
        except Exception as exc:
            logger.error("Option chain Redis write failed for %s: %s", underlying, exc)

        detail = f"expiry={expiry} spot={spot_ltp:.1f}"
        n = len(strikes_out)
        if not session_times.is_market_hours(now.astimezone(session_times.IST).time()):
            return Outcome(underlying, cs.OUT_OF_SESSION, detail, strikes=n)
        if spot_ltp <= 0:
            return Outcome(underlying, cs.NO_SPOT, detail, strikes=n)
        try:
            rows = await cs.persist_chain_snapshot(
                AsyncSessionLocal, underlying=underlying, expiry=expiry, spot=spot_ltp,
                strikes=strikes_out, snapshot_time=cs.snapshot_bucket(now, OPTION_CHAIN_INTERVAL),
            )
        except Exception as exc:
            return Outcome(underlying, cs.DB_ERROR, f"{detail}: {exc!r}", strikes=n)
        return Outcome(underlying, cs.OK, detail, strikes=n, rows_written=rows)

    # ── EOD summary loop ──────────────────────────────────────────────────────

    async def _eod_loop(self):
        """Save daily summary at 15:35 IST."""
        while self._running:
            try:
                ist   = datetime.now(timezone(timedelta(hours=5, minutes=30)))
                ist_h = ist.hour
                ist_m = ist.minute

                # weekdays only: a Saturday / Sunday row was built from stray
                # off-hours ticks and became "the previous day" (1 Nov 2026)
                if ist.weekday() < 5 and ist_h == 15 and 35 <= ist_m <= 36:
                    for underlying in ["NIFTY", "BANKNIFTY"]:
                        await self._save_daily_summary(underlying)
                    await self._fetch_vix()
                    await asyncio.sleep(120)   # avoid double-save

                await asyncio.sleep(60)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("EOD loop error: %s", e, exc_info=True)
                await asyncio.sleep(60)

    async def _save_daily_summary(self, underlying: str):
        try:
            today = date.today()
            spot_token = settings.NIFTY_TOKEN if underlying == "NIFTY" else settings.BANKNIFTY_TOKEN

            # Today's in-session candles for OHLC. The 500-candle cache spans two
            # sessions, so without the filter the high/low (and ORB, VWAP) mixed
            # yesterday in (Fri 30 Oct 2026: low 22825.05 stored, 22905.10 real).
            from app.services.market_data.timestamps import try_normalize_candle_timestamp
            def _today_in_session(c):
                ts = try_normalize_candle_timestamp(c.get("timestamp"))
                return (ts is not None and ts.date() == today
                        and dtime(9, 15) <= ts.time().replace(tzinfo=None) < dtime(15, 30))
            candles = [c for c in await redis_cache.get_candles(spot_token, "ONE_MINUTE", 500)
                       if _today_in_session(c)]
            if not candles:
                return

            opens  = [float(c.get("open",  0)) for c in candles if c.get("open")]
            highs  = [float(c.get("high",  0)) for c in candles if c.get("high")]
            lows   = [float(c.get("low",   0)) for c in candles if c.get("low")]
            closes = [float(c.get("close", 0)) for c in candles if c.get("close")]
            volumes= [float(c.get("volume",0)) for c in candles if c.get("volume")]

            if not closes: return

            day_open  = opens[0]  if opens  else closes[0]
            day_high  = max(highs)  if highs  else closes[-1]
            day_low   = min(lows)   if lows   else closes[-1]
            day_close = closes[-1]

            # ORB
            orb_h = max(highs[:15]) if len(highs) >= 15 else day_high
            orb_l = min(lows[:15])  if len(lows)  >= 15 else day_low

            # VWAP at close
            import numpy as np
            h_arr = np.array(highs); l_arr = np.array(lows)
            c_arr = np.array(closes); v_arr = np.array(volumes) if volumes else np.ones(len(closes))
            from app.strategies.indicators import vwap as calc_vwap
            vwap_arr = calc_vwap(h_arr, l_arr, c_arr, v_arr)
            vwap_close = float(vwap_arr[-1]) if len(vwap_arr) > 0 else None

            # Get OI data from latest intraday feature
            async with AsyncSessionLocal() as db:
                from sqlalchemy import select, desc
                # Fetch last intraday feature saved today (IST date = UTC date + 5:30)
                # Use timezone-aware bounds to match the snapshot_time column correctly.
                today_ist_start = datetime.combine(today, datetime.min.time()).replace(
                    tzinfo=timezone(timedelta(hours=5, minutes=30))
                )
                feat_r = await db.execute(
                    select(IntradayMarketFeature)
                    .where(
                        IntradayMarketFeature.underlying == underlying,
                        IntradayMarketFeature.snapshot_time >= today_ist_start,
                        IntradayMarketFeature.snapshot_time <= min(
                            today_ist_start + timedelta(hours=15, minutes=30), now_utc()),
                    )
                    .order_by(desc(IntradayMarketFeature.snapshot_time))
                    .limit(1)
                )
                last_feat = feat_r.scalar_one_or_none()

                # Prev day close
                from app.services.market_data.prev_session import prev_session_snapshot
                prev = await prev_session_snapshot(db, underlying, today)
                prev_close = prev.close if prev else day_open

                # Expiry info
                from app.services.broker.instrument_sync import get_active_expiries
                expiries = await get_active_expiries(db, underlying, as_of=trading_day())
                nearest_expiry = expiries[0] if expiries else None
                dte = (nearest_expiry - today).days if nearest_expiry else None

                # Upsert daily snapshot
                existing_r = await db.execute(
                    select(MarketDailySnapshot).where(
                        MarketDailySnapshot.date == today,
                        MarketDailySnapshot.underlying == underlying,
                    )
                )
                existing = existing_r.scalar_one_or_none()

                vals = dict(
                    date=today, underlying=underlying,
                    open=day_open, high=day_high, low=day_low, close=day_close,
                    prev_close=prev_close,
                    change_pct=round((day_close - prev_close) / prev_close * 100, 2) if prev_close else None,
                    orb_high=orb_h, orb_low=orb_l, vwap_close=vwap_close,
                    pdh=prev.high if prev else None,
                    pdl=prev.low  if prev else None,
                    atm_strike=round(day_close / (50 if underlying=="NIFTY" else 100)) * (50 if underlying=="NIFTY" else 100),
                    nearest_expiry=nearest_expiry,
                    days_to_expiry=dte,
                    trend="BULLISH" if day_close > vwap_close else "BEARISH" if vwap_close else "SIDEWAYS",
                )

                vals.update(closing_metrics(last_feat, today, vals["atm_strike"]))
                if existing:
                    for k, v in vals.items():
                        setattr(existing, k, v)
                else:
                    snap = MarketDailySnapshot(**vals)
                    db.add(snap)
                await db.commit()

            logger.info("EOD summary saved for %s: close=%.1f", underlying, day_close)

        except Exception as e:
            logger.error("EOD summary error for %s: %s", underlying, e, exc_info=True)

    async def _fetch_vix(self):
        """Fetch India VIX from Redis (already subscribed in feed)."""
        try:
            vix_tick = await redis_cache.get_tick(VIX_TOKEN)
            now = datetime.now(timezone.utc)
            close, error = inputs.price(vix_tick, VIX_TOKEN, now, exchange="NSE")
            if error:
                logger.info("Study daily VIX unavailable (%s)", error)
                return
            today = now.astimezone(session_times.IST).date()
            async with AsyncSessionLocal() as db:
                from sqlalchemy import select
                exists_r = await db.execute(
                    select(VIXData).where(VIXData.date == today)
                )
                if exists_r.scalar_one_or_none():
                    return
                vix = VIXData(
                    date=today,
                    close=close,
                    open=float(vix_tick.get("open", 0)) or None,
                    high=float(vix_tick.get("high", 0)) or None,
                    low=float(vix_tick.get("low",  0)) or None,
                )
                db.add(vix)
                await db.commit()
            logger.info("VIX saved: %.2f", vix.close or 0)
        except Exception as e:
            logger.error("VIX fetch error: %s", e)


# Singleton
study_collector = StudyCollector()
