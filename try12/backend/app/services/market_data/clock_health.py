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
    # A zero error code can also be printed in hexadecimal.
    error = re.search(r"^Last Sync Error:\s*(0[xX][\da-fA-F]+|\d+)\b", text, re.M)
    if not error:
        raise ValueError("Missing Windows sync result")
    age = value("Time since Last Good Sync Time")
    synced = (value("Leap Indicator") in (0, 1, 2) and 0 < value("Stratum") < 16
              and int(error[1], 16 if error[1].lower().startswith("0x") else 10) == 0
              and 0 <= age <= 600)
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
        self.streams = {}
        self.last_probe = None
        self.last_step = None

    def track(self, anchors):
        self.streams = {str(token): deque(maxlen=61) for token, _, _ in anchors}

    def probe(self):
        # Independent of broker timestamps. A wall-clock step invalidates a
        # previous offset estimate, even when the time service reports success.
        now = time.monotonic()
        wall = time.time()
        if self.last_probe:
            mono0, wall0 = self.last_probe
            delta = (wall - wall0) - (now - mono0)
            if abs(delta) >= .05:
                self.last_step = (now, round(delta * 1000, 3))
        self.last_probe = (now, wall)

    def record(self, tick):
        sec = int(time.monotonic())
        if not self.buckets or self.buckets[-1][0] != sec:
            self.buckets.append([sec, 0, 0, 0, 0, 0, 0, 0])
        b = self.buckets[-1]
        b[1] += 1
        ahead = (tick.exchange_ts or 0) - tick.received_at.timestamp() * 1000
        samples = self.streams.get(str(tick.token))
        if samples is not None:
            if not samples or samples[-1][0] != sec:
                samples.append([sec, 0, 0])
            samples[-1][1] += 1
            samples[-1][2] += int(ahead > 0)
        b[5] += int(not tick.exchange_ts)
        precise = bool(tick.exchange_ts and tick.exchange_ts % 1000)
        b[6] += int(precise)
        if ahead > 0:
            b[7] += int(precise)
            b[2] += 1
            b[3] = max(b[3], ahead)
            b[4] += int(ahead > 1000)

    async def monitor(self):
        while True:
            self.probe()
            if os.name != "nt":
                await asyncio.sleep(30)
                continue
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
        streams = {}
        for key, samples in self.streams.items():
            window = [s for s in samples if int(now) - s[0] < 60]
            n, future = sum(s[1] for s in window), sum(s[2] for s in window)
            streams[key] = dict(ticks=n, future=future, warning=future >= 10 and future * 100 >= n)
        skew = peak > 1000 or (count >= 10 and count * 100 >= total) or any(
            s["warning"] for s in streams.values())
        step = self.last_step[1] if self.last_step and now - self.last_step[0] < 90 else None
        return {**self.sample, "stale": stale, "ticks_60s": total, "future_60s": count,
                "streams_60s": streams, "wall_step_ms": step,
                "degraded": bool(stale or skew or step or self.sample.get("warning")),
                "missing_exchange_60s": sum(b[5] for b in recent),
                "subsecond_60s": sum(b[6] for b in recent),
                "subsecond_future_60s": sum(b[7] for b in recent),
                "max_ahead_ms": round(peak, 3), "over_1s": sum(b[4] for b in recent),
                "future_warning": skew}
