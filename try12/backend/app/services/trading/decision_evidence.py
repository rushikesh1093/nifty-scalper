"""Append-only PAPER signal evidence. No market reads, credentials or ledger writes."""
import asyncio
from contextlib import asynccontextmanager, closing
from contextvars import ContextVar
from dataclasses import fields, is_dataclass
from datetime import date, datetime, timezone
from enum import Enum
import hashlib
import json
import logging
import marshal
import math
from pathlib import Path
import sqlite3
from uuid import uuid4

from app.runtime.context import ctx

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[3] / "decision_evidence"
_current = ContextVar("paper_evidence", default=None)


def freeze(value):
    if isinstance(value, Enum):
        return freeze(value.value)
    if isinstance(value, date):
        return value.isoformat()
    if is_dataclass(value):
        return {f.name: freeze(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, dict):
        return {str(k): freeze(v) for k, v in value.items()}
    if isinstance(value, (tuple, list, set, frozenset)):
        return [freeze(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (int, float, str)):
        return value
    if hasattr(value, "tolist"):
        return freeze(value.tolist())
    return None


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def append(account, record):
    if account not in ("original", "improved", "shadow"):
        raise ValueError("unknown paper account")
    ROOT.mkdir(exist_ok=True)
    record["candle_versions"] = {
        name: hashlib.sha256(canonical(record[name]).encode()).hexdigest()
        for name in ("candles", "history", "futures") if record.get(name) is not None
    }
    body = canonical(record)
    digest = hashlib.sha256(body.encode()).hexdigest()
    with closing(sqlite3.connect(ROOT / (account + ".sqlite3"), timeout=0.5)) as db:
        db.executescript("""
            PRAGMA recursive_triggers=ON;
            CREATE TABLE IF NOT EXISTS decisions(
              id TEXT PRIMARY KEY, payload TEXT NOT NULL, sha256 TEXT NOT NULL);
            CREATE TRIGGER IF NOT EXISTS immutable_update BEFORE UPDATE ON decisions
              BEGIN SELECT RAISE(ABORT, 'immutable'); END;
            CREATE TRIGGER IF NOT EXISTS immutable_delete BEFORE DELETE ON decisions
              BEGIN SELECT RAISE(ABORT, 'immutable'); END;
            CREATE TRIGGER IF NOT EXISTS immutable_replace BEFORE INSERT ON decisions
              WHEN EXISTS(SELECT 1 FROM decisions WHERE id=NEW.id)
              BEGIN SELECT RAISE(ABORT, 'immutable'); END;
        """)
        db.execute("INSERT INTO decisions VALUES(?,?,?)", (record["id"], body, digest))
        db.commit()


def stamp():
    return datetime.now(timezone.utc).isoformat()


def note(**values):
    state = _current.get()
    if state is None:
        return
    try:
        if values.get("outcome") == "opened":
            values["decision_at"] = state.get("checked_at") or state.get("final_check_at")
        state.update(freeze(values))
    except Exception:
        log.exception("Could not capture paper evidence")


def health(reason):
    state = _current.get()
    if state is not None:
        state["health_checks"].append(dict(at=stamp(), reason=freeze(reason)))


def refused(reason):
    state = _current.get()
    if state is not None and state["decision_at"] is None:
        note(outcome="skipped", decision_at=stamp(), reason=reason)


def emitted(signal):
    state = _current.get()
    if state is None:
        return
    note(signal=signal, published_at=stamp())
    try:
        strategy, minute, candles, history, indicators, inputs, regime = state.pop("_inputs")
        note(source_minute=minute, candles=candles, history=history, indicators=indicators,
             regime_inputs=inputs, regime=regime, futures=getattr(strategy, "futures_candles", None))
        code = getattr(strategy.evaluate, "__code__", None)
        if code:
            note(evaluate_sha256=hashlib.sha256(marshal.dumps(code)).hexdigest())
        rc = ctx()
        if rc.evidence_account == "original":
            from app.services.market_data.feed import market_feed
            note(feed=market_feed.guard.status())
    except Exception:
        log.exception("Incomplete paper signal evidence")


@asynccontextmanager
async def scope(strategy, minute, candles, history, indicators, regime_inputs, regime):
    try:
        rc = ctx()
        account = getattr(rc, "evidence_account", None)
        enabled = account and not rc.is_replay and rc.cfg.mode == "PAPER"
    except LookupError:
        enabled = False
    if not enabled:
        yield
        return
    state = dict(schema=1, account=account, run_id=rc.run_id, started_at=stamp(),
                 outcome="unknown", decision_at=None, health_checks=[], feed=None,
                 entry_quote=None, selected_quote=None, signal_id=None, position_id=None)
    token = _current.set(state)
    try:
        # These are the actual input versions, never reloaded from revised history.
        # Defer serializing until a candidate exists.
        state["_inputs"] = (strategy, minute, candles, history, indicators, regime_inputs, regime)
        yield
    finally:
        _current.reset(token)
        if "signal" in state:
            try:
                state.update(id=uuid4().hex, recorded_at=stamp())
                await asyncio.to_thread(append, account, state)
            except Exception:
                log.exception("Lost paper decision evidence for %s", account)
