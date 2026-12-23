"""Read-only Windows clock evidence. Never rewrite receipt or exchange time."""
import asyncio
import os
import re
import subprocess
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path


def parse_status(text):
    def value(label):
        match = re.search(r"^" + label + r":\s*([-+]?\d+(?:[.,]\d+)?)", text, re.M)
        if not match:
            raise ValueError("Missing Windows clock field")
        return float(match.group(1).replace(",", "."))
    offset = round(value("Phase Offset") * 1000, 3)
    age = value("Time since Last Good Sync Time")
    synced = (value("Leap Indicator") in (0, 1, 2) and 0 < value("Stratum") < 16
              and value("Last Sync Error") == 0 and 0 <= age <= 600)
    return dict(offset_ms=offset, sync_age_s=age, synced=synced,
                warning=not synced or abs(offset) >= 50)


def read_status():
    exe = Path(os.environ["SystemRoot"]) / "System32" / "w32tm.exe"
    result = subprocess.run([str(exe), "/query", "/status", "/verbose"],
                            capture_output=True, timeout=5, text=True, errors="replace",
                            creationflags=subprocess.CREATE_NO_WINDOW, check=True)
    return parse_status(result.stdout)


class ClockHealth:
    def __init__(self):
        self.sample = {"state": "pending" if os.name == "nt" else "unsupported"}
        self.checked = None
        self.buckets = deque(maxlen=61)

    def record(self, tick):
        sec = int(time.monotonic())
        if not self.buckets or self.buckets[-1][0] != sec:
            self.buckets.append([sec, 0, 0, 0, 0])
        b = self.buckets[-1]
        b[1] += 1
        ahead = (tick.exchange_ts or 0) - tick.received_at.timestamp() * 1000
        if ahead > 0:
            b[2] += 1
            b[3] = max(b[3], ahead)
            b[4] += int(ahead > 1000)

    async def monitor(self):
        if os.name != "nt":
            return
        while True:
            try:
                self.sample = dict(state="observed", **await asyncio.to_thread(read_status))
            except Exception as exc:
                self.sample = dict(state="unavailable", warning=True, error=type(exc).__name__)
            self.checked = time.monotonic()
            self.sample["checked_at"] = datetime.now(timezone.utc).isoformat()
            await asyncio.sleep(30)

    def status(self):
        now = time.monotonic()
        recent = [b for b in self.buckets if int(now) - b[0] < 60]
        total = sum(b[1] for b in recent)
        count = sum(b[2] for b in recent)
        peak = max((b[3] for b in recent), default=0)
        stale = self.checked is not None and now - self.checked > 90
        return {**self.sample, "stale": stale, "ticks_60s": total, "future_60s": count,
                "max_ahead_ms": round(peak, 3), "over_1s": sum(b[4] for b in recent),
                "future_warning": peak > 1000 or (count >= 10 and count * 100 >= total)}
