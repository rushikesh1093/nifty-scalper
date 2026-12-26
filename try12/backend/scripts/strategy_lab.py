"""Local Strategy Lab. Run in its own interpreter, never in the trading server."""

import json
import logging
import os
import threading
from collections import Counter
from dataclasses import replace
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal
from unittest.mock import patch
from urllib.request import urlopen
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "lab_data"
LOG = ROOT / "logs"
lock = threading.Lock()
app = FastAPI(title="TradeMatrix | Strategy Lab", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"]
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:3000", "http://localhost:3000"],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-Lab"],
)
MOM = "MOMENTUM_BURST"
EMA = "EMA_RSI_PULLBACK_15M"
PM = "AFTERNOON_CONTINUATION"
NAMES = [MOM, EMA, PM]


class Study(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["model", "recorded", "forward"] = "model"
    book: Literal["both", "current", "trial"] = "both"
    strategy: list[
        Literal["MOMENTUM_BURST", "EMA_RSI_PULLBACK_15M", "AFTERNOON_CONTINUATION"]
    ] = Field(default=NAMES, min_length=1, max_length=3)
    capital: Literal[30000, 35000, 40000, 50000, 80000, 100000] = 80000
    period: Literal["all", "recent", "early", "complete"] = "all"
    experiment: Literal[
        "baseline",
        "second",
        "strike",
        "selector",
        "fallback",
        "momentum_fallback",
        "swing",
        "lock",
        "confirm",
        "spread",
        "capital",
        "stress",
        "remove",
    ] = "baseline"
    remove: Literal[
        "MOMENTUM_BURST", "EMA_RSI_PULLBACK_15M", "AFTERNOON_CONTINUATION"
    ] = PM


@lru_cache(maxsize=1)
def archive():
    from app.research import pm_second as pm

    sessions, signals = pm.inputs()
    if (LOG / "pm-second-bars.json").is_file():
        pm.extend(sessions, signals)
    pm.annotate(sessions, signals)
    return sessions, signals


def summary(rows):
    peak = balance = dd = 0
    for r in rows:
        balance = round(balance + r["net"], 2)
        peak = max(balance, peak)
        dd = max(dd, peak - balance)
    return {
        "trades": len(rows),
        "net": balance,
        "dd": round(dd, 2),
        "wins": sum(r["net"] > 0 for r in rows),
        "fees": round(sum(r["brokerage"] + r["statutory"] for r in rows), 2),
    }


def modeled(q, book, variant, capital, sessions, signals, stress=None):
    from app.research import pm_second as pm
    from app.research.quality80 import CFG, events, x

    b = x.b
    labels = pm.CANDIDATE.split("+") if book == "trial" else []
    labels += {"second": ["pm_second"], "swing": ["pm_stop15"]}.get(variant, [])
    es = [
        e
        for e in events(signals, labels)
        if e["name"] in q.strategy
        and not (variant == "remove" and e["name"] == q.remove)
    ]
    if variant == "confirm":
        es = [e for e in es if e["strong_close"]]
    if variant == "lock":
        for e in es:
            if e["name"] == MOM:
                e["lock_r"] = 0.25
    mode = {"spread": "double_spread", "low": "low_IV", "high": "high_IV"}.get(
        variant, "profile"
    )
    if stress:
        mode = stress
    compare = variant in ("expanded", "intelligent")
    if compare:
        from app.research import selector_lab

        timeline = selector_lab.history(es, sessions)
        calendar = selector_lab.expiries(sessions)
    params = b.budget_params(80000)
    params = replace(params, capital=capital, max_daily_loss=capital * 0.03)
    if params.validate():
        raise ValueError("Unsupported limits")
    original = b.contracts
    walk = b.walk
    quote = b.quote
    candidates = {}
    paths = {}

    def ranked(e, at, expiry, iv, width, p, fraction, qty):
        if compare:
            key = e["at"], e["name"]
            choices, candidates[key] = selector_lab.rank(
                e,
                at,
                expiry,
                iv,
                width,
                p,
                fraction,
                qty,
                variant,
                timeline[key],
                calendar,
            )
            return choices
        choices = original(e, at, expiry, iv, width, p, fraction, qty)
        if CFG.extra and e["name"] == EMA:
            choices = x.cheaper_first(original, 1, (EMA,), extra=True)(
                e, at, expiry, iv, width, p, fraction, qty
            )
        if variant == "strike":
            extra = original(
                e,
                at,
                expiry,
                iv,
                width,
                replace(
                    p, max_otm_strikes=3 if e["name"] == EMA else p.max_otm_strikes + 1
                ),
                fraction,
                qty,
            )
            choices += [c for c in extra if all(c.strike != a.strike for a in choices)]
        candidates[e["at"], e["name"]] = [
            {"strike": c.strike, "mid": c.ltp} for c in choices
        ]
        return choices

    # Trial retries are consecutive events. Defer any widening to the last
    # attempt, keeping its existing stop settings and expiry.
    final_attempt = {(e["at"], e["name"]): e for e in es}

    def widen(e, at, expiry, iv, width, p, fraction, qty):
        from app.research.selector_lab import fallback_choices

        key = e["at"], e["name"]
        if variant == "momentum_fallback" and e["name"] != MOM:
            return []
        if final_attempt[key] is not e:
            return []
        extra = fallback_choices(e, at, expiry, iv, width, p, fraction, qty)
        candidates[key].extend(
            {"strike": c.strike, "mid": c.ltp, "fallback": True} for c in extra
        )
        return extra

    def trace(e, *args):
        points = []

        def sample(spot, strike, at, *rest):
            val = quote(spot, strike, at, *rest)
            points.append([at.strftime("%H:%M"), val[0]])
            return val

        with patch.object(b, "quote", sample):
            result = walk(e, *args)
        paths[e["at"], e["name"]] = points
        return result

    with (
        patch.object(b, "budget_params", lambda _: params),
        patch.object(b, "contracts", ranked),
        patch.object(b, "walk", trace),
    ):
        rows, log = (
            b.run(
                es,
                sessions,
                capital,
                mode,
                *x.MODES[mode],
                sizing_fallback=widen
                if variant in ("fallback", "momentum_fallback")
                else None,
            )
            if es
            else ([], [])
        )
    pm.check(rows)
    days = Counter()
    decisions = {}
    for e, d in zip(es, log, strict=True):
        key = e["at"], e["name"]
        if d["result"] == "RETRY_INELIGIBLE":
            continue
        if key in decisions and decisions[key]["result"] not in (
            "STRATEGY_RISK_LIMIT",
            "SIZED_TO_ZERO",
        ):
            continue
        bars = sessions[date.fromisoformat(e["at"][:10])][0].candles
        j = e["idx"] + 14
        move = None
        if (
            j < len(bars)
            and (bars[j]["timestamp"] - bars[e["idx"]]["timestamp"]).total_seconds()
            == 840
        ):
            move = round(
                (bars[j]["close"] - e["opening"])
                * (1 if e["plan"]["side"] == "BUY" else -1),
                2,
            )
        decisions[key] = {
            "at": e["at"],
            "strategy": e["name"],
            "result": d["result"],
            "fallback_reason": d.get("fallback_reason"),
            "original_rejection": d.get("original_rejection"),
            "binding_clamp": d.get("binding_clamp"),
            "move": move,
            "choices": candidates.get(key, []),
            "budget": d.get("premium_budget"),
        }
    for r in rows:
        key = r["at"], r["strategy"]
        days[r["trading_day"]] += 1
        if (
            days[r["trading_day"]] > 2
            or r["planned"] > capital * 0.02 + 0.01
            or r["buy"] * r["qty"] > capital * 0.4 + 0.01
            or r["net"] != round(r["gross"] - r["brokerage"] - r["statutory"], 2)
        ):
            raise ValueError("Ledger reconciliation failed")
        r["expiry"] = str(r["expiry"])
        r["choices"] = candidates.get(key, [])
        r["path"] = paths.get(key, [])
        for i, point in enumerate(r["path"]):
            if (
                r["strategy"] == MOM
                and point[1] >= round(2 * r["buy"] - r["stop"], 2)
                and i < len(r["path"]) - 1
            ):
                r["raised"] = [
                    i,
                    b.fills.floor_tick(
                        r["buy"]
                        + (0.25 if variant == "lock" else 0) * (r["buy"] - r["stop"])
                    ),
                ]
                break
    return pack(book, variant, capital, rows, list(decisions.values()))


def pack(book, variant, capital, rows, decisions):
    return {
        "book": book,
        "variant": variant,
        "capital": capital,
        "rows": rows,
        "decisions": decisions,
        "stats": summary(rows),
        **({"unverified_exits": sum(r["exit_timing"] != "ON_TIME" for r in rows),
            "on_time_stats": summary([r for r in rows if r["exit_timing"] == "ON_TIME"])}
           if rows and all("exit_timing" in r for r in rows) else {}),
    }


def model(q, books):
    from app.research import pm_second as pm
    from app.research.frequency80 import cached_evidence

    sessions, signals = archive()
    days = {
        d
        for d, (s, _) in sessions.items()
        if {
            "all": True,
            "early": str(d) < pm.SPLIT,
            "recent": str(d) >= pm.SPLIT,
            "complete": not s.missing_minutes,
        }[q.period]
    }
    signals = [e for e in signals if date.fromisoformat(e["at"][:10]) in days]
    variants = [("baseline", q.capital)]
    if q.experiment == "selector":
        variants += [("expanded", q.capital), ("intelligent", q.capital)]
    elif q.experiment == "capital":
        variants += [("capital", k) for k in (50000, 80000, 100000) if k != q.capital]
    elif q.experiment == "stress":
        variants += [(v, q.capital) for v in ("spread", "low", "high")]
    elif q.experiment != "baseline":
        variants.append((q.experiment, q.capital))
    b = pm.x.b
    index = b.eight_strategy.BarIndex(
        [bar for s, _ in sessions.values() for bar in s.candles]
    )
    with (
        patch.object(b.strategies, "resample", index),
        patch.object(b, "evaluate", cached_evidence()),
    ):
        results = [
            modeled(q, book, v, k, sessions, signals)
            for v, k in variants
            for book in books
        ]
    return {
        "range": f"{min(days)} – {max(days)}",
        "coverage": f"{len(days)} sessions · {sum(not sessions[d][0].missing_minutes for d in days)} complete · {len({e['at'][:10] for e in signals if e.get('vix')})} days with VIX at a candidate",
        "results": results,
    }


def snapshot(q, books):
    results = []
    if q.source == "forward":
        with urlopen("http://127.0.0.1:8020/status", timeout=5) as resp:
            state = json.load(resp)
        period = state["since"][:10] + " – " + state["updated"][:19].replace("T", " ")
        coverage = (
            f"Observer snapshot · {len(state['alerts'])} alerts · Closed trades only"
        )
    else:
        period = "2026-12-16"
        coverage = "Saved replay · 375 minutes · 374 VIX bars · First entry and exit checked with ticks"
    for book in books:
        rows = []
        decisions = []
        if q.source == "forward":
            data = state[book]
            if data["profile"]["capital"] != 80000:
                raise ValueError("Account profile changed")
            for p in data["positions"]:
                if p["open"]:
                    continue
                rows.append(
                    {
                        "at": p["entry"],
                        "strategy": p["strategy"],
                        "symbol": p["symbol"],
                        "qty": p["qty"],
                        "buy": p["buy"],
                        "stop": p["initial_stop"],
                        "sell": p["sell"],
                        "exit_time": p["exit"][11:19],
                        "exit_reason": p["reason"],
                        "gross": p["gross"],
                        "brokerage": p["brokerage"],
                        "statutory": p["tax"],
                        "net": p["net"],
                        "events": p["events"],
                    }
                )
            for s in data["signals"]:
                decisions.append(
                    {
                        "at": s["at"],
                        "strategy": s["strategy"],
                        "result": "FILLED" if s["trade"] else s["code"] or s["status"],
                        "reason": s["reason"],
                    }
                )
        else:
            folder = LOG / "pm_second" if q.experiment == "second" else LOG
            data = json.loads(
                (folder / f"session-2026-12-16-ticks-{book}.json").read_text()
            )
            for t in data["trades"]:
                points = []
                for tick in json.loads((LOG / "replay-dec16-ticks.json").read_text()):
                    ts = tick["ts"][11:19]
                    if (
                        tick["token"] == "58665"
                        and t["symbol"] == "NIFTY22DEC2625700PE"
                        and t["entry_time"][11:19] <= ts < t["exit_time"][11:19]
                    ):
                        if points and points[-1][0] == ts:
                            points.pop()
                        points.append([ts, tick["ltp"]])
                rows.append(
                    {
                        "at": t["entry_time"],
                        "strategy": t["plan"]["strategy"],
                        "symbol": t["symbol"],
                        "qty": t["qty"],
                        "buy": t["entry"],
                        "sell": t["exit"],
                        "exit_time": t["exit_time"][11:19],
                        "exit_reason": t["reason"],
                        "gross": t["gross"],
                        "brokerage": t["brokerage"],
                        "statutory": t["charges"],
                        "net": t["net"],
                        "source": t["source"],
                        "path": points,
                    }
                )
            for s in data["signals"]:
                decisions.append(
                    {
                        "at": s["time"],
                        "strategy": s["strategy"],
                        "result": (s["skip"].split(":")[0] if s["skip"] else "FILLED"),
                        "reason": s["skip"],
                    }
                )
        rows.sort(key=lambda t: t["at"])
        results.append(pack(book, q.experiment, 80000, rows, decisions))
    return {"range": period, "coverage": coverage, "results": results}


def calculate(q):
    books = ["current", "trial"] if q.book == "both" else [q.book]
    if q.source == "model":
        return model(q, books)
    data = snapshot(q, books)
    if q.experiment == "second":
        data["results"] = (
            snapshot(q.model_copy(update={"experiment": "baseline"}), books)["results"]
            + data["results"]
        )
    return data


@app.get("/health")
def health():
    return {"service": "strategy-lab", "busy": lock.locked()}


@app.get("/runs")
def history():
    return [
        json.loads(f.read_text(encoding="utf8"))
        for f in sorted(
            OUT.glob("*.meta"), key=lambda p: p.stat().st_mtime, reverse=True
        )[:50]
    ]


@app.get("/runs/{key}")
def fetch(key: str):
    if (
        len(key) != 32
        or not all(c in "0123456789abcdef" for c in key)
        or not (OUT / f"{key}.json").is_file()
    ):
        raise HTTPException(404)
    return FileResponse(
        OUT / f"{key}.json",
        media_type="application/json",
        filename=f"strategy-lab-{key[:8]}.json",
    )


@app.post("/runs")
def run(q: Study, x_lab: str = Header()):
    if x_lab != "offline":
        raise HTTPException(403)
    if q.source != "model" and (
        q.capital != 80000
        or q.period != "all"
        or set(q.strategy) != set(NAMES)
        or q.experiment
        not in (["baseline", "second"] if q.source == "recorded" else ["baseline"])
    ):
        raise HTTPException(422, "Snapshot settings are fixed")
    if q.experiment == "remove" and (
        q.remove not in q.strategy or len(set(q.strategy)) < 2
    ):
        raise HTTPException(422, "Choose a strategy to remove from a group")
    if not lock.acquire(False):
        raise HTTPException(409, "A study is running. Try again shortly.")
    try:
        data = calculate(q)
        key = uuid4().hex
        meta = {
            "id": key,
            "created": datetime.now().astimezone().isoformat(),
            "config": q.model_dump(),
            "range": data["range"],
        }
        OUT.mkdir(exist_ok=True)
        for ext, payload in [("json", {**meta, **data}), ("meta", meta)]:
            tmp = OUT / f"{key}.tmp"
            tmp.write_text(json.dumps(payload, allow_nan=False), encoding="utf8")
            tmp.replace(OUT / f"{key}.{ext}")
        return meta
    except Exception as exc:
        logging.getLogger(__name__).exception("Research job failed")
        raise HTTPException(
            503, "Research data unavailable. Check the lab log and source files."
        ) from exc
    finally:
        lock.release()


def isolate():
    os.environ.update(
        POSTGRES_HOST="127.0.0.1",
        POSTGRES_PORT="1",
        REDIS_HOST="127.0.0.1",
        REDIS_PORT="1",
        ANGEL_API_KEY="",
        ANGEL_PASSWORD="",
        ANGEL_CLIENT_ID="",
        ANGEL_TOTP_SECRET="",
        ALERT_TELEGRAM_BOT_TOKEN="",
        ALERT_TELEGRAM_CHAT_ID="",
        LOG_DIR="",
    )


if __name__ == "__main__":
    isolate()
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8021, access_log=False)
