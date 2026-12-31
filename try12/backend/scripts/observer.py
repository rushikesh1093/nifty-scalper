"""Read-only observer on 127.0.0.1:8020. Only observer_data receives writes."""

import asyncio
import json
import logging
import socket
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import redis.asyncio as redis
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy import text

from app.core.config import settings
from app.services.market_data.data_health import in_session, quote_checks
from app.services.market_data.timestamps import IST, try_normalize_candle_timestamp
from app.services.trading import fills
from scripts.observer_books import (
    TRIAL,
    marks,
    primary,
    readonly,
    snapshot,
    trial,
    universe,
)
from scripts.observer_metrics import NAMES, P, alerts, compare, local, metrics, missed

OUT = TRIAL.parent.parent / "observer_data"
LOG = logging.getLogger("observer")
API = "http://127.0.0.1:8000"
ENDPOINTS = {
    "backend": API + "/health",
    "worker": "http://127.0.0.1:8018/status",
    "market": API + "/api/v1/market/data-health",
    "runner": API + "/api/v1/trading/signals/diagnostics",
}


def save(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf8"
    )
    tmp.replace(path)


def gaps(bars, now):
    start = now.replace(hour=9, minute=15, second=0, microsecond=0)
    if now.weekday() > 4 or now < start:
        return None
    times = {
        t.replace(second=0, microsecond=0)
        for b in bars
        if (t := try_normalize_candle_timestamp(b.get("timestamp")))
    }
    minutes = min(375, max(0, int(((now - start).total_seconds() - 10) // 60)))
    return sum(start + timedelta(minutes=i) not in times for i in range(minutes))


async def chain(cache, now):
    result = {}
    for name, token in (
        ("NIFTY", settings.NIFTY_TOKEN),
        ("BANKNIFTY", settings.BANKNIFTY_TOKEN),
    ):
        bars = [
            json.loads(b)
            for b in await cache.lrange(f"ohlc:{token}:ONE_MINUTE", -500, -1)
        ]
        spot = float(
            await cache.get("ltp:" + token) or (bars[-1]["close"] if bars else 0)
        )
        if not spot:
            raise ValueError("No reference price")
        async with primary() as db:
            rows = await universe(db, name, spot, now.date())
        ids = [str(r.token) for r in rows]
        raw = await cache.mget(["tick:" + k for k in ids]) if ids else []
        ticks = {k: json.loads(v) if v else None for k, v in zip(ids, raw)}
        # A tick arriving during the instrument lookup is not future-dated.
        observed = datetime.now(IST)
        quotes = quote_checks(ticks, observed, P.stale_tick_seconds, P.max_spread_pct)
        usable = 0
        for tick in ticks.values():
            if not tick or not fills.quote_valid(
                tick.get("best_bid"),
                tick.get("best_ask"),
                fills.tick_age_seconds(tick, observed),
                P,
            ):
                continue
            if (
                (tick.get("ltp") or 0) > 0
                and (tick.get("oi") or 0) >= P.min_oi
                and (tick.get("volume") or 0) >= P.min_volume
                and 200
                * (tick["best_ask"] - tick["best_bid"])
                / (tick["best_ask"] + tick["best_bid"])
                <= P.max_spread_pct
            ):
                usable += 1
        result[name] = {
            "contracts": len({(r.expiry, r.strike, r.option_type) for r in rows}),
            "expiries": sorted({str(r.expiry) for r in rows}),
            "lots": sorted({r.lot_size for r in rows}),
            "gaps": gaps(bars, now),
            "completed_today": len({
                t.replace(second=0, microsecond=0) for b in bars
                if (t := try_normalize_candle_timestamp(b.get("timestamp")))
                and t.date() == now.date() and in_session(t) and t < now.replace(second=0, microsecond=0)
            }),
            "usable": usable if in_session(now) else None,
            "quotes": quotes,
        }
    return result


def summarize(book, now):
    rows = book["positions"]
    signals = book["signals"]
    issues = book["guards"] + alerts(rows, now)
    if (
        in_session(now)
        and "09:18" <= now.strftime("%H:%M") < "15:05"
        and (not book["cycle"] or (now - local(book["cycle"])).total_seconds() > 150)
    ):
        issues.append("No recent NIFTY evaluation cycle")
    if (
        sum(
            g["count"]
            for g in book["gates"]
            if g["code"].endswith(("_ERROR", "_FAILED"))
        )
        >= 2
    ):
        issues.append("Repeated processing failures today")
    today = now.date().isoformat()
    positions_today = [t for t in rows if t["entry"][:10] == today]
    if len(positions_today) > book["profile"]["max_trades_per_day"]:
        issues.append("Daily trade cap exceeded")
    if metrics(positions_today)["net"] <= -book["profile"]["max_daily_loss"]:
        issues.append("Daily loss budget reached")
    return {
        **book,
        "alerts": issues,
        "metrics": metrics(rows),
        "missed": missed(signals),
        "by_strategy": {
            k: metrics([x for x in rows if x["strategy"] == k]) for k in sorted(NAMES)
        },
    }


def health_checks(parts, now):
    issues = []
    if parts.get("epoch_unavailable"):
        issues.append("Trial ledger unavailable")
    for key in ("backend", "runner", "worker", "market", "chain", "current", "trial"):
        if key not in parts:
            issues.append(key + " unavailable")
    health = parts.get("backend", {})
    if health and (
        health.get("status") != "ok"
        or health.get("redis") != "ok"
        or not health.get("session_valid")
        or not health.get("feed_connected")
    ):
        issues.append("Check broker session, feed and Redis")
    if health.get("history_status") == "degraded":
        issues.append("Historical candle verification unavailable")
    if health and health.get("low_disk"):
        issues.append("Low disk space")
    if health and (health.get("subscriptions") or 0) < 173:
        issues.append("Fewer than 173 core subscriptions")
    runner = parts.get("runner", {})
    for block in runner.get("blockers") or []:
        if block.get("code") == "INSUFFICIENT_CANDLES":
            # A normal warm-up is not a feed outage. Never suppress a real gap.
            u = parts.get("chain", {}).get(block.get("underlying"), {})
            elapsed = now.hour * 60 + now.minute - (9 * 60 + 15)
            if (0 <= elapsed < 20 and u and not u.get("gaps")
                    and u.get("completed_today", -1) >= elapsed):
                continue
        if block.get("severity") == "blocking" and block.get("code") != "MARKET_CLOSED":
            issues.append("Current · " + str(block.get("message") or block.get("code")))
    if runner and not runner.get("runner_running"):
        issues.append("Current runner stopped")
    worker = parts.get("worker", {})
    if worker and (
        not worker.get("updated")
        or (now - local(worker["updated"])).total_seconds() > 35
        or worker.get("state") not in ("Monitoring", "Waiting for weekday session")
    ):
        issues.append("Trial paused or heartbeat stale")
    if in_session(now) and parts.get("market", {}).get("status") in ("WARN", "FAIL"):
        issues.append("Feed integrity warning")
    for name, u in parts.get("chain", {}).items():
        if (
            u["contracts"] != 84
            or len(u["expiries"]) != 2
            or not u["lots"]
            or min(u["lots"]) <= 0
        ):
            issues.append(name + " instrument coverage incomplete")
        if u["gaps"]:
            issues.append(name + " missing one-minute candles")
        if in_session(now):
            for key, reason in (("no_tick", "missing ticks"), ("stale", "stale quotes"),
                                ("crossed", "crossed quotes"), ("one_sided", "one-sided quotes")):
                count = u["quotes"].get(key, 0)
                if count:
                    issues.append(f"{name} options: {count} {reason}")
        if u["usable"] == 0:
            issues.append(name + " no qualifying quotes")
    for key in ("current", "trial"):
        issues.extend(key + " · " + v for v in parts.get(key, {}).get("alerts", []))
    if (
        "current" in parts
        and "trial" in parts
        and parts["current"]["profile"] != parts["trial"]["profile"]
    ):
        issues.append("Paper profiles differ")
    return issues


async def replay_skips(book, now, archive):
    """SQLite returns naive UTC; replay after conversion, never update the source signal."""
    from sqlalchemy import select

    from app.db.models.ohlc import OHLC
    from app.services.trading.shadow_outcomes import shadow_outcome

    days = {}
    for s in book["signals"]:
        at = local(s["at"])
        if (
            s["status"] != "SKIPPED"
            or not s["plan"]
            or s["shadow_r"] is not None
            or at.date() == now.date()
            and now.strftime("%H:%M") < "15:36"
        ):
            continue
        key = s["id"] + " " + s["at"]
        if key not in archive:
            start = at.replace(hour=9, minute=15, second=0, microsecond=0)
            if start not in days:
                async with primary() as db:
                    bars = (
                        (
                            await db.execute(
                                select(
                                    OHLC.timestamp,
                                    OHLC.open,
                                    OHLC.high,
                                    OHLC.low,
                                    OHLC.close,
                                    OHLC.volume,
                                )
                                .where(
                                    OHLC.token == settings.NIFTY_TOKEN,
                                    OHLC.interval == "ONE_MINUTE",
                                    OHLC.timestamp < start + timedelta(minutes=375),
                                )
                                .order_by(OHLC.timestamp.desc())
                                .limit(500)
                            )
                        )
                        .mappings()
                        .all()
                    )
                days[start] = [
                    {**b, "timestamp": local(b["timestamp"])} for b in reversed(bars)
                ]
            bars = days[start]
            today = [b for b in bars if b["timestamp"] >= start]
            if len(today) != 375 or any(
                b["timestamp"] != start + timedelta(minutes=i)
                for i, b in enumerate(today)
            ):
                if (now - start).days >= 1:
                    archive[key] = {"exit": "INCOMPLETE_DATA", "r_net": None}
                else:
                    continue
            else:
                archive[key] = shadow_outcome(
                    s["plan"],
                    s["strategy"],
                    at,
                    today,
                    [b for b in bars if b["timestamp"] < start],
                )
            save(OUT / "shadow.json", archive)
        s["shadow_r"] = archive[key]["r_net"]
        s["shadow_exit"] = archive[key]["exit"]


async def get_json(client, url):
    resp = await client.get(url)
    resp.raise_for_status()
    return resp.json()


async def collect(app, client, cache, engine, now):
    data = {"updated": now.isoformat(), "live": in_session(now)}
    results = await asyncio.gather(
        *(get_json(client, u) for u in ENDPOINTS.values()),
        asyncio.wait_for(chain(cache, now), 9),
        return_exceptions=True,
    )
    for k, v in zip([*ENDPOINTS, "chain"], results):
        if isinstance(v, Exception):
            LOG.warning("%s unavailable (%s)", k, type(v).__name__)
        else:
            data[k] = v
    if "runner" in data:
        data["runner"] = {
            k: data["runner"].get(k)
            for k in (
                "runner_running",
                "session_window_open",
                "blockers",
                "capital",
                "mode",
            )
        }
    if "worker" in data:
        data["worker"] = {
            k: data["worker"].get(k) for k in ("state", "updated", "since")
        }
    try:
        async with trial(engine) as db:
            since = local(
                await db.scalar(text("SELECT since FROM comparison WHERE id=1"))
            )
        data["since"] = since.isoformat()
    except Exception as exc:
        LOG.exception("Comparison epoch unavailable (%s)", type(exc).__name__)
        data["epoch_unavailable"] = True
        if not app.state.since:
            return data
        since = local(app.state.since)
        data["since"] = since.isoformat()
    if app.state.since != data["since"]:
        save(OUT / "epoch.json", data["since"])
    app.state.since = data["since"]
    for label, ctx in (("current", primary()), ("trial", trial(engine))):
        try:
            async with ctx as db:
                book = await snapshot(db, label, since, now)
            for t in book["positions"]:
                key = t["id"] + " " + t["entry"]
                if key not in app.state.archive:
                    try:
                        async with primary() as db:
                            values = await marks(db, t, now)
                        t.update(values)
                        if (
                            t["exit"]
                            and (now - local(t["exit"])).total_seconds() > 120
                            and (t["ticks"] or (now - local(t["exit"])).days >= 1)
                        ):
                            app.state.archive[key] = values
                            save(OUT / "marks.json", app.state.archive)
                    except Exception as exc:
                        book["guards"].append(
                            "Excursion sample unavailable for " + t["id"]
                        )
                        LOG.exception("Sample failed (%s)", type(exc).__name__)
                else:
                    t.update(app.state.archive[key])
                if t["open"] and in_session(now):
                    try:
                        tick = await cache.get("tick:" + t["token"])
                        age = fills.tick_age_seconds(
                            json.loads(tick) if tick else None, datetime.now(IST)
                        )
                    except (redis.RedisError, ValueError, TimeoutError):
                        age = None
                    if age is None or age > P.stale_tick_seconds:
                        book["guards"].append(t["id"] + " stale or missing quote")
            try:
                await replay_skips(book, now, app.state.shadow)
            except Exception:
                LOG.exception("Spot replay unavailable")
                book["guards"].append("Skipped signal replay incomplete")
            data[label] = summarize(book, now)
        except Exception:
            LOG.exception("%s read failed", label)
    if "current" in data and "trial" in data:
        data["comparison"] = compare(
            data["current"]["signals"], data["trial"]["signals"]
        )
    return data


def daily(state, day, incidents):
    report = {
        "date": day,
        "as_of": state["updated"],
        "incidents": incidents,
        "alerts": state["alerts"],
    }
    for label in ("current", "trial"):
        if label not in state:
            continue
        b = state[label]
        signals = [s for s in b["signals"] if s["at"][:10] == day]
        positions = [p for p in b["positions"] if p["entry"][:10] == day]
        report[label] = {
            "signals": signals,
            "fired": len(signals),
            "skipped": sum(s["status"] == "SKIPPED" for s in signals),
            "positions": positions,
            "metrics": metrics(positions),
            "missed": missed(signals),
            "gates": b["gates"],
            "evaluated": b["evaluated"],
            "alerts": b["alerts"],
        }
    if "current" in report and "trial" in report:
        report["comparison"] = compare(
            report["current"]["signals"], report["trial"]["signals"]
        )
    report["health"] = {
        k: state.get(k) for k in ("backend", "market", "chain", "worker")
    }
    return report


def read_file(path, default):
    return json.loads(path.read_text(encoding="utf8")) if path.exists() else default


def publish(app, data, now):
    day = now.date().isoformat()
    path = OUT / f"events-{day}.json"
    history = read_file(path, [])
    data["alerts"] = health_checks(data, now)
    if (
        history
        and (now - local(history[-1].get("until", history[-1]["at"]))).total_seconds()
        > 100
    ):
        data["alerts"].append("Monitoring gap over 100 seconds")
    if (
        not history
        or history[-1]["alerts"] != data["alerts"]
        or (now - local(history[-1].get("until", history[-1]["at"]))).total_seconds()
        > 100
    ):
        history.append({"at": now.isoformat(), "alerts": data["alerts"]})
    else:
        history[-1]["until"] = now.isoformat()
    save(path, history)
    data["incidents"] = history[-30:]
    report = OUT / f"report-{day}.json"
    if (
        now.weekday() < 5
        and now.strftime("%H:%M") >= "15:40"
        and (
            not report.exists()
            or (
                now.strftime("%H:%M") < "16:00"
                and now.timestamp() - report.stat().st_mtime >= 120
            )
            or ("comparison" in data and "comparison" not in read_file(report, {}))
        )
    ) and ("comparison" in data or not report.exists()):
        save(report, daily(data, day, history))
    data["reports"] = sorted(
        (p.stem[7:] for p in OUT.glob("report-*.json")), reverse=True
    )
    data["daily"] = {
        k: v["metrics"]
        for k, v in daily(data, day, []).items()
        if k in ("current", "trial")
    }
    app.state.data = data


async def loop(app, client, cache, engine):
    while True:
        now = datetime.now(IST)
        try:
            data = await asyncio.wait_for(collect(app, client, cache, engine, now), 25)
            publish(app, data, now)
        except Exception:
            LOG.exception("Observer snapshot failed")
            app.state.data = {
                "updated": now.isoformat(),
                "alerts": ["Snapshot failed. Retrying."],
            }
        await asyncio.sleep(20 if in_session(now) else 45)


@asynccontextmanager
async def lifespan(app):
    OUT.mkdir(exist_ok=True)
    engine = readonly(TRIAL)
    cache = redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_timeout=2,
        socket_connect_timeout=6,
        max_connections=2,
    )
    app.state.data = {"alerts": ["Starting"]}
    app.state.shadow = read_file(OUT / "shadow.json", {})
    app.state.archive = read_file(OUT / "marks.json", {})
    app.state.since = read_file(OUT / "epoch.json", None)
    async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
        task = asyncio.create_task(loop(app, client, cache, engine))
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await cache.aclose()
            await engine.dispose()


app = FastAPI(title="TradeMatrix | Paper monitor", lifespan=lifespan, openapi_url=None, docs_url=None, redoc_url=None)


@app.get("/")
async def home():
    return FileResponse(Path(__file__).with_name("observer.html"))


@app.get("/status")
async def status():
    return app.state.data


@app.get("/report/{day}")
async def report(day: str):
    if day not in app.state.data.get("reports", []):
        raise HTTPException(404)
    return FileResponse(OUT / f"report-{day}.json", filename=f"paper-{day}.json")


@app.get("/today")
async def today():
    data = app.state.data
    if not data.get("updated"):
        raise HTTPException(503)
    day = data["updated"][:10]
    return daily(data, day, read_file(OUT / f"events-{day}.json", []))


if __name__ == "__main__":
    with socket.socket() as sock:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", 8020))
        uvicorn.Server(uvicorn.Config(app, access_log=False)).run(sockets=[sock])
