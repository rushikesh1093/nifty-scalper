"""Read-only Windows clock evidence. Never rewrite receipt or exchange time."""
import asyncio
import logging
import os
import re
import subprocess
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from app.services.market_data.clock_journal import Journal, Recovery, in_market
from app.services.market_data.timestamps import IST

logger = logging.getLogger(__name__)

MAX_SYNC_AGE = 600


def _burst(total, future):
    return future >= 10 and future * 100 >= total


def _window_burst(rows, sec):
    total = future = 0
    for row in reversed(rows):
        if sec - row[0] >= 60:
            break
        total += row[1]
        future += row[2]
    return _burst(total, future)


def _lead_stats(values):
    values = sorted(values)
    if not values:
        return {}
    return dict(sample_size=len(values), median_lead_ms=round(values[len(values)//2], 3),
                p95_lead_ms=round(values[int(.95*(len(values)-1))], 3),
                max_lead_ms=round(values[-1], 3))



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
    code = int(error[1], 16 if error[1].lower().startswith("0x") else 10)
    synced = (value("Leap Indicator") in (0, 1, 2) and 0 < value("Stratum") < 16
              and code == 0
              and 0 <= age <= MAX_SYNC_AGE)
    return dict(offset_ms=offset, sync_age_s=age, synced=synced, sync_error=code,
                warning=not synced or abs(offset) >= 50)


def read_status():
    if os.name != "nt":
        raise OSError("Windows clock evidence unavailable")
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
        self.recovery = None
        self.sync_observed = None
        self.last_disagreement = None
        self.anchor_names = {}

    def track(self, anchors):
        self.anchor_names = {str(token): name for token, name, _ in anchors}
        self.streams = {token: deque(maxlen=61) for token in self.anchor_names}
        if self.recovery:
            self.recovery.reset()

    def probe(self, *, advance=True):
        # Independent of broker timestamps. A wall-clock step invalidates a
        # previous offset estimate, even when the time service reports success.
        now = time.monotonic()
        wall = time.time()
        if self.last_probe:
            mono0, wall0 = self.last_probe
            delta = (wall - wall0) - (now - mono0)
            if abs(delta) >= .05:
                self.last_step = (now, round(delta * 1000, 3))
                if self.recovery:
                    self.recovery.reset()
        # Status reads can invalidate evidence, never move the reference point.
        if advance:
            self.last_probe = (now, wall)

    def _sync_age(self, now):
        age = self.sample.get("sync_age_s")
        if age is None or self.sync_observed is None:
            return age
        return age + max(0, now - self.sync_observed)


    def record(self, tick):
        sec = int(time.monotonic())
        if not self.buckets or self.buckets[-1][0] != sec:
            self.buckets.append([sec, 0, 0, 0, 0, 0, 0, 0])
        b = self.buckets[-1]
        b[1] += 1
        ahead = (tick.exchange_ts or 0) - tick.received_at.timestamp() * 1000
        precise = bool(tick.exchange_ts and tick.exchange_ts % 1000)
        samples = self.streams.get(str(tick.token))
        if samples is not None:
            if not samples or samples[-1][0] != sec:
                samples.append([sec, 0, 0, 0, 0, [], 0])
            samples[-1][1] += 1
            samples[-1][2] += int(ahead > 0)
            samples[-1][3] += int(not tick.exchange_ts)
            samples[-1][4] += int(precise)
            samples[-1][6] += int(precise and ahead > 0)
            if tick.exchange_ts and len(samples[-1][5]) < 256:
                samples[-1][5].append((ahead, precise))
        b[5] += int(not tick.exchange_ts)
        b[6] += int(precise)
        if ahead > 0:
            b[7] += int(precise)
            b[2] += 1
            b[3] = max(b[3], ahead)
            b[4] += int(ahead > 1000)
            # A burst can be diluted by later traffic before the next poll.
            # Revoke qualification at the crossing, independent of dashboard reads.
            if self.recovery and self.recovery.good and (
                    ahead > 1000 or _window_burst(self.buckets, sec)
                    or (samples and _window_burst(samples, sec))):
                self.recovery.reset()
                self.last_disagreement = dict(token=str(tick.token),
                                              receipt=tick.received_at.isoformat(),
                                              exchange_ms=tick.exchange_ts,
                                              lead_ms=round(ahead, 3))

    def begin(self, directory):
        self.last_step = self.last_probe = None
        self.recovery = Recovery()
        self.journal = Journal(directory)
        self.run = uuid.uuid4().hex
        self.daily = {}
        self.write_error = self.previous_block = None
        self.last_delivery = None
        self.sync_observed = self.last_disagreement = None
        self.anchor_names.clear()
        self.buckets.clear()
        self.streams.clear()
        self.checked = None
        self.sample = {"state": "pending"}

    def assess(self, local, delivery, snapshot, mono):
        # A handshake, an old clean snapshot or an empty window cannot qualify.
        host = ("clock_unverified" if snapshot.get("state") != "observed"
                or snapshot.get("stale") or not snapshot.get("synced")
                else "clock_step" if snapshot.get("wall_step_ms") is not None
                else "clock_drift" if snapshot.get("warning") else None)
        fault = host
        if in_market(local):
            outages = delivery.get("outages") or []
            identity = (delivery.get("generation"), outages[-1].get("end") if outages else None)
            if self.last_delivery != identity:
                self.recovery.reset()
            self.last_delivery = identity
            if delivery.get("stale") is not False or delivery.get("awaiting_streams"):
                fault = "delivery_stale"
            elif snapshot["future_warning"]:
                fault = "future_ticks"
            elif not self.streams or any(s["ticks"] <= s["missing"] for s in snapshot["streams_60s"].values()):
                fault = "anchors_unverified"
        self.recovery.observe(local, mono, fault)
        return host or "ok", fault

    async def sample_once(self, local, delivery, reader):
        self.probe()
        started = time.monotonic()
        try:
            sample = dict(state="observed", **await asyncio.to_thread(reader))
        except Exception as exc:
            sample = dict(state="unavailable", warning=True, error=type(exc).__name__)
        self.checked = time.monotonic()
        # A probe finishing after the previous attestation expired cannot
        # silently carry the previous recovery streak across that gap.
        previous_age = self._sync_age(self.checked)
        if previous_age is not None and previous_age > MAX_SYNC_AGE:
            self.recovery.reset()
        self.sample = sample
        self.sync_observed = started
        self.sample["checked_at"] = local.astimezone(timezone.utc).isoformat()
        state = delivery()
        snapshot = self.status(details=True, local=local)
        host, fault = self.assess(local, state, snapshot, self.checked)
        block = fault
        if in_market(local) and not block and not self.recovery.ready(local, self.checked):
            block = "clock_recovering"
        if block != self.previous_block:
            logger.log(logging.WARNING if block else logging.INFO,
                       "Clock and delivery check at %s: %s", local.isoformat(), block or "clear")
            self.previous_block = block
        if local.weekday() >= 5 or local.strftime("%H:%M") < "08:45":
            return
        if local.strftime("%H:%M") > "15:31" and self.daily.get("day") == str(local.date()):
            return
        for key in ("daily", "readiness", "journal_error"):
            snapshot.pop(key, None)
        row = dict(at=local.isoformat(), run=self.run, mono=self.checked, host=host,
                   block=block, clock=snapshot, healthy_checks=self.recovery.good,
                   generation=state.get("generation"), awaiting=state.get("awaiting_streams"))
        try:
            self.daily = await asyncio.to_thread(self.journal.append, row)
            self.write_error = None
        except Exception as exc:
            if not self.write_error:
                logger.exception("Clock diagnostic write failed")
            self.write_error = type(exc).__name__

    async def monitor(self, delivery):
        # Align probes with IST half minutes so startup time cannot shift the slots.
        while True:
            try:
                await self.sample_once(datetime.now(IST), delivery, read_status)
            except Exception:
                self.recovery.reset()
                self.sample = dict(state="unavailable", warning=True)
                logger.exception("Clock check failed")
            await asyncio.sleep(30 - time.time() % 30)

    def status(self, *, details=False, local=None):
        if self.recovery and self.last_probe:
            self.probe(advance=False)
        now = time.monotonic()
        age = self._sync_age(now)
        expired = age is not None and age > MAX_SYNC_AGE
        recent = [b for b in self.buckets if int(now) - b[0] < 60]
        total = sum(b[1] for b in recent)
        count = sum(b[2] for b in recent)
        peak = max((b[3] for b in recent), default=0)
        stale = expired or (self.checked is not None and now - self.checked > 90)
        streams = {}
        for key, samples in self.streams.items():
            window = [s for s in samples if int(now) - s[0] < 60]
            n, future = sum(s[1] for s in window), sum(s[2] for s in window)
            subsecond = sum(s[4] for s in window)
            sub_future = sum(s[6] for s in window)
            streams[key] = dict(name=self.anchor_names[key], ticks=n, future=future,
                                missing=sum(s[3] for s in window), subsecond=subsecond,
                                subsecond_future=sub_future, whole_second_future=future-sub_future,
                                warning=_burst(n, future))
            if details:
                values = [pair for s in window for pair in s[5]]
                streams[key].update(_lead_stats(x for x, _ in values))
                streams[key]["subsecond_lead"] = _lead_stats(x for x, precise in values if precise)
                streams[key]["whole_second_lead"] = _lead_stats(x for x, precise in values if not precise)
        skew = peak > 1000 or _burst(total, count) or any(s["warning"] for s in streams.values())
        step = self.last_step[1] if self.last_step and now - self.last_step[0] < 90 else None
        extra = {}
        if self.recovery:
            local = local or datetime.now(IST)
            if stale or skew or step or self.sample.get("warning"):
                self.recovery.reset()
            extra = dict(readiness=dict(ready=self.recovery.ready(local, now),
                                        session=in_market(local), delivery=self.last_delivery,
                                        healthy_checks=self.recovery.good),
                         daily=self.daily if self.daily.get("day") == str(local.date()) else {},
                         journal_error=self.write_error)
        if age is not None:
            extra["effective_sync_age_s"] = round(age, 3)
        if expired:
            extra.update(synced=False, warning=True)
        extra["last_qualification_loss"] = self.last_disagreement
        extra["clock_faults"] = [reason for reason, active in (
            ("sync_expired", expired), ("host_unverified", not self.sample.get("synced")),
            ("host_offset", abs(self.sample.get("offset_ms") or 0) >= 50),
            ("wall_step", step is not None), ("exchange_ahead", skew),
        ) if active]
        return {**self.sample, **extra, "stale": stale, "ticks_60s": total, "future_60s": count,
                "streams_60s": streams, "wall_step_ms": step,
                "degraded": bool(stale or skew or step or self.sample.get("warning")),
                "missing_exchange_60s": sum(b[5] for b in recent),
                "subsecond_60s": sum(b[6] for b in recent),
                "subsecond_future_60s": sum(b[7] for b in recent),
                "max_ahead_ms": round(peak, 3), "over_1s": sum(b[4] for b in recent),
                "future_warning": skew}
