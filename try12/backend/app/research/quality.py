"""Non-destructive v1 archive quarantine. Run with python -m app.research.quality FILE."""
import json
import math
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from datetime import date, datetime, time
from pathlib import Path


def reason(minute, expiry, ltp, bid, ask):
    try:
        stamp = datetime.fromisoformat(minute)
        if stamp.date() > date.fromisoformat(expiry):
            return "expired"
        if stamp.weekday() >= 5 or not time(9, 15) <= stamp.time() < time(15, 30):
            return "outside_regular_session"
        if any(not math.isfinite(x) or x <= 0 for x in (ltp, bid, ask)):
            return "invalid_price"
        if bid > ask:
            return "crossed"
    except (TypeError, ValueError, OverflowError):
        return "malformed"
    return None


def scan(path):
    counts = Counter()
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True)) as db:
        db.execute("pragma query_only=on")
        for row in db.execute("select minute, expiry, ltp, bid, ask from opt_min"):
            counts[reason(*row) or "eligible"] += 1
    return dict(counts)


if __name__ == "__main__":
    print(json.dumps(scan(sys.argv[1]), indent=2))
