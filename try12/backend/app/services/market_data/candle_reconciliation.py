"""Read-only reconciliation of closed index/futures bars. Never feed corrections to trading."""
import math
from datetime import datetime, timedelta

FIELDS = ("open", "high", "low", "close", "volume")
STATES = {"pending", "matched", "confirmed_difference", "unresolved"}
MAX_RECHECKS = 3
MIN_INTERVAL = timedelta(minutes=1)


def validate_snapshot(data, day, token, symbol):
    if (data["symbol"], data["day"], data["token"]) != (symbol, str(day), token):
        raise ValueError("Wrong candle audit identity")
    differences = data["discrepancies"]
    records = data["reconciliation"]
    if not isinstance(differences, dict) or not differences.keys() <= records.keys():
        raise ValueError("Missing candle evidence")
    for key, item in records.items():
        stamp = datetime.fromisoformat(key)
        checked = datetime.fromisoformat(item["checked"])
        if (stamp.tzinfo is None or checked.tzinfo is None or stamp.date() != day
                or checked.date() != day or item["state"] not in STATES
                or not isinstance(item["rechecks"], int) or not 0 <= item["rechecks"] <= MAX_RECHECKS
                or (item["state"] == "matched") != (key not in differences)):
            raise ValueError("Invalid candle audit entry")
        for side in ("live", "broker", "first_live", "first_broker"):
            if not all(math.isfinite(item[side][field]) for field in FIELDS):
                raise ValueError("Invalid candle audit values")


def due(status, now):
    return {datetime.fromisoformat(key) for key, item in status.get("reconciliation", {}).items()
            if item["state"] == "pending"
            and now - datetime.fromisoformat(item["checked"]) >= MIN_INTERVAL}


def observe(status, stamp, local, history, now, error=None):
    """Require two spaced, consistent observations of both sides of a dispute."""
    key = stamp.isoformat()
    records = status.setdefault("reconciliation", {})
    previous = records.get(key)
    live = {k: local[k] for k in FIELDS}
    broker = {k: history[k] for k in FIELDS} if history else None
    fields = [k for k in FIELDS if broker and live[k] != broker[k]]
    if previous and now - datetime.fromisoformat(previous["checked"]) < MIN_INTERVAL:
        return
    if previous and previous["state"] != "pending":
        previous = None  # A newly flagged boundary starts a fresh comparison.
    if not previous and not fields:
        return
    if fields:
        status.setdefault("discrepancies", {})[key] = fields
    if previous:
        item = dict(previous, rechecks=previous["rechecks"] + 1)
    else:
        item = dict(first_broker=broker, first_live=live, first_checked=now.isoformat(), rechecks=0)
    item.update(checked=now.isoformat(), state="pending")
    if broker is None:
        item["error"] = error or "Missing broker minute"
    else:
        item.pop("error", None)
        item.update(live=live, broker=broker)
        if previous and not previous.get("error") and (
                previous["live"] == live and previous["broker"] == broker):
            item["state"] = "confirmed_difference" if fields else "matched"
            if not fields:
                status.get("discrepancies", {}).pop(key, None)
    if item["state"] == "pending" and item["rechecks"] >= MAX_RECHECKS:
        item["state"] = "unresolved"
    records[key] = item
