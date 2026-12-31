"""Trading Intelligence Centre. Only intelligence_data receives persistent analytics."""

import asyncio
import json
import logging
import math
from types import SimpleNamespace

from app.services.trading import fills
from app.services.trading.option_selector import choose_expiry
import shutil
import socket
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import date, datetime
from itertools import groupby
from pathlib import Path

import httpx
import redis.asyncio as redis
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy import select

from app.core.config import settings
from app.db.models.paper_trade import PaperPosition
from app.services.market_data.data_health import in_session
from app.services.market_data.timestamps import IST
from app.services.trading.session_times import entry_cutoff
from app.services.trading.signal_diagnostics import session_window_open
from scripts.intel_analysis import BOOKS, DDL, analyse, compare, record, sample, walk
from scripts.observer_books import TRIAL, primary, readonly, snapshot, trial, universe
from scripts.observer_metrics import P, local, metrics

ROOT = TRIAL.parents[1] / "intelligence_data"
SHADOW = TRIAL.parents[1] / "shadow_data" / "momentum.sqlite3"
LOG = logging.getLogger("intelligence")
EXPECTED_EXPIRIES = {"NIFTY": 2, "BANKNIFTY": 2}
EXPECTED_CONTRACTS = 42 * sum(EXPECTED_EXPIRIES.values())
SLOTS = {
    "08:55": "Database, Redis and authentication",
    "09:05": "Contracts and profiles",
    "09:15": "Feed and candles",
    "09:20": "Quote coverage",
    "15:35": "Reconciliation",
}
SPOTS = {"NIFTY": settings.NIFTY_TOKEN, "BANKNIFTY": settings.BANKNIFTY_TOKEN}
URLS = {
    "monitor": "8020/status",
    "shadow": "8022/status",
    "trial": "8018/status",
    "health": "8000/health",
}


def connect(root):
    db = sqlite3.connect(root / "centre.sqlite3", timeout=3)
    db.row_factory = sqlite3.Row
    return db


def prepare(root):
    if root.resolve() != root:
        raise RuntimeError("Expected private storage")
    root.mkdir(exist_ok=True)
    file = root / "centre.sqlite3"
    if file.is_symlink() or (file.exists() and file.stat().st_nlink != 1):
        raise RuntimeError("Expected private database")
    with closing(connect(root)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(DDL)


async def contracts(cache, now):
    rows = []
    prices = await cache.mget(["ltp:" + str(token) for token in SPOTS.values()])
    for name, value in zip(SPOTS, prices, strict=True):
        if not value:
            bars = await cache.lrange(f"ohlc:{SPOTS[name]}:ONE_MINUTE", -1, -1)
            value = json.loads(bars[-1])["close"] if bars else None
        if not value:
            continue
        async with primary() as db:
            found = await universe(db, name, float(value), now.date())
        rows.extend(
            (
                name,
                str(i.token),
                str(i.expiry),
                float(i.strike),
                i.option_type.value,
                i.lot_size,
            )
            for i in found
        )
    return rows


async def capture(cache, items, now=None):
    values = await cache.mget(
        ["tick:" + i[1] for i in items] + ["ltp:" + str(k) for k in SPOTS.values()]
    )
    now = now or datetime.now(IST)
    spots = dict(zip(SPOTS, values[len(items) :], strict=True))
    data = []
    for item, v in zip(items, values[: len(items)], strict=True):
        try:
            tick = json.loads(v) if v else {}
            if not isinstance(tick, dict):
                tick = {}
            data.append(sample(now, item, tick, spots[item[0]]))
        except (TypeError, ValueError, OverflowError):
            data.append(sample(now, item, {}, spots[item[0]]))
    return data


def eligible_groups(groups, at):
    """All banded expiries, or the selector's morning fallback if none qualify."""
    selected = set()
    for name in EXPECTED_EXPIRIES:
        expiries = {date.fromisoformat(str(exp)) for index, exp in groups if index == name and exp}
        # Ask the same selector about each multi-day expiry so research
        # coverage includes every permitted band, not just its first choice.
        policy = dict(today=at.date(), now_t=at.time(), underlying=name, tp=P)
        banded = {exp for exp in expiries if (exp - at.date()).days >= 2
                  and choose_expiry([exp], **policy).expiry is not None}
        if not banded:
            fallback = choose_expiry(sorted(expiries), **policy).expiry
            if fallback:
                banded.add(fallback)
        selected.update((name, exp.isoformat()) for exp in banded)
    return selected


def quote_issue(row):
    if not row[15]:
        return "missing"
    age = row[17]
    if age is None or not 0 <= age <= P.stale_tick_seconds:
        return "stale"
    bid, ask, ltp = row[8:11]
    if not bid or not ask or not 0 < bid <= ask:
        return "invalid_pair"
    if not ltp or ltp <= 0:
        return "invalid_ltp"
    return None if row[-1] else "wide"


def capture_summary(rows, now):
    """Separate market data delivery from the stricter paper quote filter."""
    groups = {(r[2], r[3]) for r in rows}
    at = datetime.fromtimestamp(rows[0][0], IST) if rows else now
    eligible = eligible_groups(groups, at)
    trading = {r[1] for r in rows if (r[2], r[3]) in eligible}
    reasons = {r[1]: quote_issue(r) for r in rows}
    fresh = {token for token, reason in reasons.items() if reason in (None, "wide", "invalid_ltp")}
    valid = {token for token, reason in reasons.items() if reason is None}
    issues = {key: sorted(t for t, reason in reasons.items() if reason == key)
              for key in ("missing", "stale", "invalid_pair", "invalid_ltp", "wide")}
    return {
        "mode": "Recording",
        "expected": [r[1] for r in rows],
        "contracts": len({r[1] for r in rows}),
        "fresh": len(fresh),
        "fresh_tokens": sorted(fresh),
        "tokens": sorted(valid),
        "valid": len(valid),
        "quote_issues": issues,
        "trading_contracts": len(trading),
        "trading_valid": len(trading & valid),
        "trading_wide": len(trading.intersection(issues["wide"])),
        "wide_tokens": issues["wide"],
        "invalid_ltp": issues["invalid_ltp"],
        "spread_limit": P.quote_max_spread_pct,
        "received": sum(bool(r[15]) for r in rows),
        "at": datetime.fromtimestamp(rows[0][0], IST).isoformat() if rows else now.isoformat(),
    }


async def capture_with_retry(cache, items, now):
    """Keep one coherent snapshot per slot. Never splice or forward-fill."""
    rows = await capture(cache, items)
    initial = capture_summary(rows, now)
    if not rows or initial["fresh"] == len(items):
        return rows
    await asyncio.sleep(0.25)
    try:
        retry = await capture(cache, items)
    except Exception as exc:
        LOG.warning("Quote retry failed (%s), retaining first batch", type(exc).__name__)
        return rows
    if not retry or int(retry[0][0] // 60) != int(rows[0][0] // 60):
        return rows
    later = capture_summary(retry, now)
    if (later["fresh"] > initial["fresh"]
            and set(initial["tokens"]).issubset(later["tokens"])):
        return retry
    return rows


def store_batch(root, rows):
    if shutil.disk_usage(root).free < 5 * 1024**3:
        raise RuntimeError("Below 5 GiB reserve")
    with closing(connect(root)) as db:
        record(db, rows)


async def recorder(state, cache):
    items = []
    last = None
    while True:
        now = datetime.now(IST)
        try:
            if (
                not last
                or not items
                or last.date() != now.date()
                or (now - last).total_seconds() >= (60 if in_session(now) else 600)
            ):
                items = await contracts(cache, now)
                last = now
            if in_session(now):
                rows = await capture_with_retry(cache, items, now)
                await asyncio.to_thread(store_batch, ROOT, rows)
                state.capture = capture_summary(rows, now)
            else:
                state.capture = {
                    "mode": "Outside session",
                    "contracts": len(items),
                    "fresh": None,
                    "received": None,
                    "at": now.isoformat(),
                }
        except Exception as e:  # noqa: BLE001 - isolate recorder failures
            state.capture = {
                "mode": "Unavailable",
                "error": type(e).__name__,
                "at": now.isoformat(),
            }
            last = None
            LOG.warning("Recorder unavailable: %s", type(e).__name__)
        await asyncio.sleep(10 if in_session(now) else 20)


async def read_book(source, label, since, now):
    async with source as db:
        b = await snapshot(db, label, since, now)
        ids = [int(t["id"].split("-P")[-1]) for t in b["positions"]]
        tags = {}
        if ids:
            tags = {
                k: bool((v or {}).get("momentum_fallback"))
                for k, v in await db.execute(
                    select(PaperPosition.id, PaperPosition.entry_indicators).where(
                        PaperPosition.id.in_(ids)
                    )
                )
            }
        for t in b["positions"]:
            t["fallback"] = tags[int(t["id"].split("-P")[-1])]
        return b


async def fetch(client, key):
    try:
        response = await client.get("http://127.0.0.1:" + URLS[key])
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError):
        return {}


def coverage(backend, cap):
    expected = set(cap.get("expected", []))
    if not expected or "sent_nfo" not in backend:
        return None
    sent = set(backend["sent_nfo"])
    fresh = set(cap.get("fresh_tokens", cap.get("tokens", [])))
    return {"expected": len(expected), "sent": len(expected & sent),
            "fresh": len(expected & fresh),
            "missing": sorted(expected - sent),
            "unpriced": sorted((expected & sent) - fresh)}


def cycle_stale(book, now):
    """Entry cycles stop at cutoff. Heartbeats and square-off are checked separately."""
    if not book.get("cycle"):
        return True
    last = local(book["cycle"])
    if last > now or last.date() != now.date():
        return True
    profile = book.get("profile") or {}
    buffer = profile.get("entry_cutoff_buffer_min")
    if (profile.get("square_off_time") and isinstance(buffer, int) and buffer >= 0
            and any(g.get("stage") == "CYCLE" and g.get("code") == "AFTER_ENTRY_CUTOFF"
                    and g.get("count", 0) > 0 for g in book.get("gates", []))):
        cutoff = entry_cutoff(profile["square_off_time"], buffer)
        due = datetime.combine(now.date(), cutoff, tzinfo=now.tzinfo)
        # Preserve a genuine stall before the last expected evaluation.
        now = min(now, due)
    return (now - last).total_seconds() > 180


def candle_alerts(recovery):
    """Keep validation conservative even when the historical reference is stable."""
    issues = []
    for symbol, info in recovery.items():
        if info.get("audit_error"):
            issues.append(f"{symbol} {info['audit_error']}")
        records = info.get("reconciliation") or {}
        differences = info.get("discrepancies") or {}
        confirmed = sum(records.get(key, {}).get("state") == "confirmed_difference"
                        for key in differences)
        if confirmed:
            label = "live candle differs" if confirmed == 1 else "live candles differ"
            issues.append(f"{symbol}: {confirmed} {label} from confirmed broker history")
        if info.get("unconfirmed") or len(differences) > confirmed:
            issues.append(f"{symbol} has unconfirmed or disputed candle evidence")
    return issues


def health(parts, books, cap, now):
    issues = []
    h = parts["health"]
    if (
        h.get("status") != "ok"
        or h.get("redis") != "ok"
        or not h.get("feed_connected")
        or not h.get("session_valid")
    ):
        issues.append("Check backend, Redis or broker session")
    if h.get("history_status") == "degraded":
        issues.append("Historical candle verification unavailable")
    clock = h.get("clock") or {}
    publisher = h.get("publisher") or {}
    if clock.get("warning") or clock.get("stale"):
        issues.append("Check Windows time synchronization or drift")
    if clock.get("future_warning"):
        issues.append("Future timestamps rejected in the last minute")
    if publisher.get("pressure") or publisher.get("degraded"):
        issues.append("Quote publisher under pressure")
    if (h.get("delivery") or {}).get("stale"):
        issues.append("Required market stream stalled")
    issues.extend(candle_alerts(h.get("minute_recovery") or {}))
    current = coverage(h, cap)
    if in_session(now) and current and current["missing"]:
        issues.append(f'{len(current["missing"])} current option tokens missing from subscription sends')
    writer = h.get("writer")
    if writer and (not writer["running"] or writer["commit_uncertain"]):
        issues.append("Tick writer stopped or commit unconfirmed")
    if writer and (writer["dropped"] or writer["cache_errors"]):
        issues.append("Tick or candle delivery gap since startup")
    if h.get("low_disk"):
        issues.append("Low disk space")
    monitor = parts["monitor"]
    for label, b in books.items():
        for t in b["positions"]:
            if (
                t["open"]
                and in_session(now)
                and t["token"] not in cap.get("tokens", [])
            ):
                reason = next((key for key, tokens in cap.get("quote_issues", {}).items()
                               if str(t["token"]) in tokens), "missing")
                issues.append(f"{label} open contract {t['token']} unverified ({reason.replace('_', ' ')})")
    # Workers wait after the signal window. Quote recording continues to 15:30.
    expect_worker = (in_session(now) and now.strftime("%H:%M") >= "09:20"
                     and session_window_open(now, settings.SESSION_START_IST, settings.SESSION_END_IST))
    if expect_worker:
        for k in ("trial", "shadow"):
            if parts[k].get("state") != "Monitoring":
                issues.append(k + " not monitoring during session")
    for k, limit in [("monitor", 120), ("trial", 40), ("shadow", 40)]:
        d = parts[k]
        if not d.get("updated") or (now - local(d["updated"])).total_seconds() > limit:
            issues.append(k + " heartbeat stale or missing")
        if k != "monitor" and d.get("state") not in (
            "Monitoring",
            "Waiting for weekday session",
        ):
            issues.append(k + " worker paused or unavailable")
    if not monitor.get("runner", {}).get("runner_running"):
        issues.append("Original runner unavailable")
    issues.extend(str(x) for x in monitor.get("alerts", []))
    if (
        cap.get("error")
        or not cap.get("at")
        or (now - local(cap["at"])).total_seconds() > 45
    ):
        issues.append("Recorder unavailable or stale")
    if now.strftime("%H:%M") >= "09:05" and (
        cap.get("contracts") != EXPECTED_CONTRACTS or (h.get("subscriptions") or 0) < 173
    ):
        issues.append("Check option coverage and subscriptions")
    if in_session(now):
        if not cap.get("received"):
            issues.append("No option ticks")
        if now.strftime("%H:%M") >= "09:20" and (cap.get("fresh") or 0) < EXPECTED_CONTRACTS:
            details = cap.get("quote_issues", {})
            for key, label in (("missing", "missing ticks"), ("stale", "stale or invalid timestamps"),
                               ("invalid_pair", "invalid bid/ask pairs")):
                if details.get(key):
                    issues.append(f"Incomplete fresh bid/ask coverage: {len(details[key])} {label}")
            if not details or cap.get("contracts") != EXPECTED_CONTRACTS:
                issues.append(f"Incomplete fresh bid/ask coverage ({cap.get('fresh') or 0}/{EXPECTED_CONTRACTS})")
        if cap.get("invalid_ltp"):
            issues.append(f"{len(cap['invalid_ltp'])} fresh quotes missing a positive last price")
        if monitor.get("market", {}).get("status") != "OK":
            issues.append("Check candle and quote integrity")
    for label in BOOKS:
        if label not in books:
            issues.append(label + " ledger unreadable")
            continue
        b = books[label]
        issues.extend(label + " / " + x for x in b["guards"])
        if (
            expect_worker
            and cycle_stale(b, now)
        ):
            issues.append(label + " cycle stale")
        for t in b["positions"]:
            if t["open"] and now.strftime("%H:%M") >= "15:16":
                issues.append(label + " still open after square-off")
            if (
                not t["open"]
                and abs(t["gross"] - t["tax"] - t["brokerage"] - t["net"]) > 0.02
            ):
                issues.append(label + " net mismatch " + t["id"])
    return list(dict.fromkeys(issues))


def daily(data, day):
    report = {}
    for k, b in data.items():
        trades = [t for t in b["trades"] if t["entry"][:10] == day]
        skipped = [s for s in b["skipped"] if s["at"][:10] == day]
        report[k] = {
            "metrics": metrics(trades),
            "trades": trades,
            "skips": skipped,
            "gates": b["gates"],
            "evaluated": b["evaluated"],
            "signals": sum(1 for s in b["signal_times"] if s[:10] == day),
        }
    return report


def verified_stop_quote(trade):
    """Require a contemporaneous executable bid AND reproduce the conservative fill."""
    detail = trade.get("sizing") or {}
    quote = detail.get("exit_quote") or {}
    pricing = detail.get("exit_pricing") or {}
    try:
        if (trade["exit_source"] not in ("LTP_GAP", "STOP_CAP")
                or pricing["source"] != trade["exit_source"]
                or not pricing["reason"].startswith("SL")
                or not trade["reason"].startswith("SL")):
            return False
        age = fills.tick_age_seconds(quote, local(trade["exit"]))
        qty = trade["qty"]
        bid, ask, ltp = (float(quote[k]) for k in ("best_bid", "best_ask", "ltp"))
        trigger = float(pricing["trigger"])
        if (not all(math.isfinite(x) and x > 0 for x in (bid, ask, ltp, trigger))
                or age is None or not 0 <= quote["age_s"] <= age + 0.001
                or not 0 < qty <= quote["best_bid_qty"] or quote["quantity"] != qty
                or not 0 <= pricing["quote_slippage_pct"] < 100
                or not 0 < pricing["stale_tick_seconds"] <= P.stale_tick_seconds
                or not 0 < pricing["quote_max_spread_pct"] <= P.quote_max_spread_pct):
            return False
        policy = SimpleNamespace(forward_trio=True, **pricing)
        if not fills.quote_valid(bid, ask, age, policy):
            return False
        return fills.exit_fill(trigger, ltp, bid, ask, age, pricing["reason"], policy) == (
            trade["sell"], trade["exit_source"])
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return False


def session_coverage(db, now, report):
    """Trading minutes require a valid snapshot across all eligible expiries.
    Keep strict full-chain and fresh bid/ask counts independent.
    Use the actual rotating contract set. Capture emits one row per
    expected token even when no tick exists. A batch must also meet the
    independent subscription count check, not just cover its own subset.
    """
    start = now.replace(hour=9, minute=15, second=0, microsecond=0).timestamp()
    end = now.replace(hour=15, minute=30, second=0, microsecond=0).timestamp()
    valid_samples = 0
    by_token = {}
    for token, expected, valid in db.execute(
        """SELECT token, count(*), sum(ok) FROM
           (SELECT token, cast(at/60 AS INTEGER) AS m, max(valid) AS ok
            FROM quotes WHERE at>=? AND at<? GROUP BY token,m) GROUP BY token""",
        (start, end),
    ):
        by_token[token] = {"expected_minutes": expected, "valid_minutes": valid}
    # Keep the full-chain metric. Never combine contracts from different snapshots.
    batches = db.execute(
        """SELECT at, name, expiry, count(*), sum(valid),
                  sum(CASE WHEN age BETWEEN 0 AND ? AND bid > 0 AND ask >= bid
                           THEN 1 ELSE 0 END)
           FROM quotes WHERE at>=? AND at<? GROUP BY at,name,expiry ORDER BY at""",
        (P.stale_tick_seconds, start, end))
    strict_minutes, trading_minutes, fresh_minutes, any_valid = set(), set(), set(), set()
    per_expiry = EXPECTED_CONTRACTS // sum(EXPECTED_EXPIRIES.values())
    for timestamp, rows in groupby(batches, key=lambda row: row[0]):
        groups = {(name, expiry): (n, good, fresh)
                  for _, name, expiry, n, good, fresh in rows}
        minute = int(timestamp // 60)
        count, valid, fresh = map(sum, zip(*groups.values()))
        valid_samples += valid
        if valid:
            any_valid.add(minute)
        if count != EXPECTED_CONTRACTS:
            continue
        if valid == count:
            strict_minutes.add(minute)
        if fresh == count:
            fresh_minutes.add(minute)
        # Fail closed on an incomplete or malformed rotating chain.
        if any(sum(index == name for index, _ in groups) != size
               for name, size in EXPECTED_EXPIRIES.items()):
            continue
        if any(n != per_expiry for n, _, _ in groups.values()):
            continue
        eligible = eligible_groups(groups, datetime.fromtimestamp(timestamp, IST))
        # Both chains must be present above, but either index may have no eligible expiry.
        if eligible and all(groups[key][1] == groups[key][0] for key in eligible):
            trading_minutes.add(minute)
    gaps = []
    for name, book in report.items():
        for t in book["trades"]:
            if not t["exit"]:
                gaps.append([name, t["id"], "open"])
                continue
            detail = t.get("sizing") or {}
            for leg, side in (("entry", "ask"), ("exit", "bid")):
                if leg == "exit" and verified_stop_quote(t):
                    continue
                quote = detail.get(leg + "_quote") or {}
                age = fills.tick_age_seconds(quote, local(t[leg]))
                if (age is None or age > P.stale_tick_seconds
                        or not isinstance(quote.get("age_s"), (float, int))
                        or not fills.quote_valid(quote.get("best_bid"), quote.get("best_ask"),
                                                 quote.get("age_s"), P)
                        or t.get(leg + "_source") != side.upper()):
                    gaps.append([name, t["id"], leg + " quote unverified"])
            first, last = (int(local(t[k]).timestamp() // 60) for k in ("entry", "exit"))
            covered = db.execute(
                """SELECT count(distinct cast(at/60 AS INTEGER)) FROM quotes
                   WHERE token=? AND valid=1 AND at>=? AND at<?""",
                (t["token"], first * 60, (last + 1) * 60),
            ).fetchone()[0]
            if covered != last - first + 1:
                gaps.append([name, t["id"], "missing contract minute"])
    return {"valid_samples": valid_samples, "minutes_with_quotes": len(any_valid),
            "complete_minutes": len(strict_minutes),
            "fresh_minutes": len(fresh_minutes),
            "trading_minutes": len(trading_minutes), "contracts": by_token, "trade_gaps": gaps,
            "outages": quote_outages(db, start, end)}


def quote_outages(db, start, end):
    """Distinguish missing recorder minutes from captures with no valid quotes."""
    seen = dict(db.execute(
        """SELECT cast(at/60 AS INTEGER), max(valid) FROM quotes
           WHERE at>=? AND at<? GROUP BY cast(at/60 AS INTEGER)""", (start, end)))
    ranges = []
    for minute in range(int(start // 60), int(end // 60)):
        if seen.get(minute):
            continue
        reason = "no_valid_quotes" if minute in seen else "no_capture"
        stamp = datetime.fromtimestamp(minute * 60, IST).isoformat()
        if not ranges or ranges[-1]["reason"] != reason or ranges[-1]["end"] != stamp:
            ranges.append(dict(reason=reason, start=stamp, minutes=0))
        ranges[-1]["end"] = datetime.fromtimestamp((minute + 1) * 60, IST).isoformat()
        ranges[-1]["minutes"] += 1
    return ranges


def validation_reasons(report, issues, checks, coverage):
    reasons = []
    if len(report) != 3:
        reasons.append("Incomplete book set")
    for label, book in report.items():
        if not book["evaluated"]:
            reasons.append(label + " no evaluations")
        if book["metrics"]["open"]:
            reasons.append(label + " open positions")
    reasons.extend(issues)
    if set(checks) - set(SLOTS):
        reasons.append("Unexpected check slots")
    for slot in SLOTS:
        if slot not in checks:
            reasons.append(slot + " check missing")
        elif checks[slot]:
            reasons.append(slot + " check failed")
    if "trading_minutes" in coverage:
        if coverage["trading_minutes"] < 350:
            reasons.append("Fewer than 350 complete trading-expiry quote minutes")
    elif coverage["complete_minutes"] < 350:
        reasons.append("Fewer than 350 complete quote minutes")
    if coverage["trade_gaps"]:
        reasons.append("Incomplete execution evidence")
    return reasons


def diagnostics(h):
    return {k: h.get(k) for k in ("clock", "delivery", "publisher",
                                   "minute_recovery", "delivery_audit") if h.get(k)}


def archive(db, now, data, issues, cap, evidence=None):
    day = str(now.date())
    hm = now.strftime("%H:%M")
    if now.weekday() < 5:
        for slot in SLOTS:
            due = now.replace(
                hour=int(slot[:2]), minute=int(slot[3:]), second=0, microsecond=0
            )
            if 0 <= (now - due).total_seconds() < 120:
                db.execute(
                    "INSERT OR IGNORE INTO checks VALUES(?,?,?,?)",
                    (day, slot, now.isoformat(), json.dumps(issues)),
                )
        if (
            hm >= "15:35"
            and not db.execute("SELECT 1 FROM reports WHERE day=?", (day,)).fetchone()
        ):
            report = daily(data, day)
            checks = {
                k: json.loads(v)
                for k, v in db.execute(
                    "SELECT slot,result FROM checks WHERE day=?", (day,)
                )
            }
            coverage = session_coverage(db, now, report)
            reasons = validation_reasons(report, issues, checks, coverage)
            eligible = not reasons
            body = {
                "day": day,
                "created": now.isoformat(),
                "books": report,
                "alerts": issues,
                "recorder": cap,
                "coverage": coverage,
                "checks": checks,
                "eligible": eligible,
                "validation_reasons": reasons,
                "diagnostics": evidence or {},
            }
            db.execute(
                "INSERT INTO reports VALUES(?,?)",
                (day, json.dumps(body, allow_nan=False)),
            )
        db.commit()
    checks = {
        slot: {"at": at, "alerts": json.loads(alerts)}
        for slot, at, alerts in db.execute(
            "SELECT slot,at,result FROM checks WHERE day=?", (day,)
        )
    }
    schedule = [
        {"slot": k, "task": v, "check": checks.get(k)} for k, v in SLOTS.items()
    ]
    records = []
    dates = []
    for d, body in db.execute("SELECT day,body FROM reports ORDER BY day"):
        r = json.loads(body)
        cov = r.get("coverage", {})
        dates.append({"day": d, "eligible": r["eligible"],
                      "reasons": r.get("validation_reasons", []),
                      "coverage": {k: cov.get(k) for k in (
                          "trading_minutes", "complete_minutes", "fresh_minutes", "minutes_with_quotes",
                          "trade_gaps")}})
        if r["eligible"]:
            records.append(
                {"day": d, **{k: v["metrics"]["net"] for k, v in r["books"].items()}}
            )
    return schedule, dates, walk(records)


def build(root, parts, books, cap, since, now):
    issues = health(parts, books, cap, now)
    if now.strftime("%H:%M") >= "15:35" and now.weekday() < 5:
        for k, b in books.items():
            if not b["evaluated"]:
                issues.append(k + " no strategy evaluations today")
    with closing(connect(root)) as db:
        data = analyse(db, books, now)
        for k, b in books.items():
            data[k]["signal_times"] = [s["at"] for s in b["signals"]]
        schedule, reports, validation = archive(db, now, data, issues, cap, diagnostics(parts["health"]))
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        samples = db.execute(
            "SELECT count(*) FROM quotes WHERE at>=?", (start.timestamp(),)
        ).fetchone()[0]
        latest = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM quotes WHERE at=(SELECT max(at) FROM quotes WHERE at>=?) ORDER BY name,expiry,strike,side",
                (start.timestamp(),),
            )
        ]
    return {
        "service": "intelligence",
        "updated": now.isoformat(),
        "since": since.isoformat(),
        "live": in_session(now),
        "books": data,
        "matched": compare(books),
        "recorder": {**cap, "samples": samples, "latest": latest},
        "alerts": issues,
        "health": parts["health"].get("status"),
        "diagnostics": diagnostics(parts["health"]),
        "subscriptions": parts["health"].get("subscriptions"),
        "coverage": coverage(parts["health"], cap),
        "writer": parts["health"].get("writer"),
        "schedule": schedule,
        "reports": reports,
        "validation": validation,
        "today": daily(data, str(now.date())),
    }


async def watch(state, client, engines):
    since = None
    while not state.capture:
        await asyncio.sleep(0.2)
    while True:
        try:
            results = await asyncio.gather(*(fetch(client, k) for k in URLS))
            parts = dict(zip(URLS, results, strict=True))
            if parts["shadow"].get("since") and parts["trial"].get("since"):
                since = max(local(parts[k]["since"]) for k in ("shadow", "trial"))
            if not since:
                raise RuntimeError("Waiting for comparison start")
            now = datetime.now(IST)
            sources = [primary(), *(trial(e) for e in engines)]
            found = await asyncio.gather(
                *(
                    read_book(src, label, since, now)
                    for src, label in zip(sources, BOOKS, strict=True)
                ),
                return_exceptions=True,
            )
            books = {
                label: b
                for label, b in zip(BOOKS, found, strict=True)
                if isinstance(b, dict)
            }
            state.data = await asyncio.to_thread(
                build, ROOT, parts, books, state.capture, since, now
            )
        except Exception as e:
            LOG.exception("Snapshot unavailable")
            state.data = {
                "service": "intelligence",
                "alerts": ["Snapshot unavailable / " + type(e).__name__],
            }
        await asyncio.sleep(30)


@asynccontextmanager
async def lifespan(app):
    prepare(ROOT)
    app.state.capture = {}
    app.state.data = {"service": "intelligence", "alerts": ["Starting"]}
    engines = [readonly(p) for p in (TRIAL, SHADOW)]
    cache = redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_timeout=2,
        socket_connect_timeout=3,
        max_connections=2,
    )
    async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
        tasks = [
            asyncio.create_task(recorder(app.state, cache)),
            asyncio.create_task(watch(app.state, client, engines)),
        ]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await cache.aclose()
            for e in engines:
                await e.dispose()


app = FastAPI(title="TradeMatrix | Trading Intelligence Centre", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/")
async def home():
    return FileResponse(Path(__file__).with_suffix(".html"))


@app.get("/status")
async def status():
    return app.state.data


@app.get("/report/{day}")
def report(day: date):
    with closing(connect(ROOT)) as db:
        row = db.execute("SELECT body FROM reports WHERE day=?", (str(day),)).fetchone()
    if not row:
        raise HTTPException(404, "No report")
    return json.loads(row[0])


@app.get("/quotes/{token}")
def quotes(token: int):
    with closing(connect(ROOT)) as db:
        return [
            dict(row)
            for row in db.execute(
                "SELECT * FROM quotes WHERE token=? ORDER BY at DESC LIMIT 200",
                (str(token),),
            )
        ]


if __name__ == "__main__":
    with socket.socket() as sock:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", 8023))
        uvicorn.Server(uvicorn.Config(app, access_log=False)).run(sockets=[sock])
