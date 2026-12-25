"""Clock evidence is append-only. A restart recovers observations, never permission."""
import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from app.services.market_data.timestamps import IST

SLOTS = ("08:45", "09:00", "09:10")


def in_market(local):
    return local.weekday() < 5 and 555 <= local.hour * 60 + local.minute < 930


class Recovery:
    """Only new host measurements may advance the healthy streak."""
    def __init__(self):
        self.day = self.last = self.first = None
        self.good = 0

    def reset(self):
        self.good = 0
        self.last = self.first = None

    def observe(self, local, mono, fault):
        if self.day != local.date() or not in_market(local) or fault:
            self.reset()
        self.day = local.date()
        if fault or not in_market(local):
            return
        if self.last is not None:
            if mono - self.last > 45 or mono < self.last:
                self.reset()
            elif mono - self.last < 20:
                return
        if self.first is None:
            self.first = mono
        self.last = mono
        self.good += 1

    def ready(self, local, mono):
        return (self.day == local.date() and in_market(local) and self.good >= 3
                and 0 <= mono - self.last <= 45 and mono - self.first >= 55)


class Journal:
    def __init__(self, directory):
        self.root = Path(directory) / "clock" if directory else None
        self.day = None

    def _apply(self, row):
        at = datetime.fromisoformat(row["at"]).astimezone(IST)
        hm = at.strftime("%H:%M")
        if str(at.date()) != self.day:
            raise ValueError("wrong clock log day")
        if (not isinstance(row["run"], str) or not isinstance(row["mono"], (float, int))
                or not isinstance(row["host"], str)
                or (row["block"] is not None and not isinstance(row["block"], str))):
            raise ValueError("invalid observation")
        if hm in SLOTS and hm not in self.slots:
            self.slots[hm] = row["host"]
        if in_market(at):
            self.samples += 1
        # Never interpolate an outage across a restart or a long monitoring gap.
        if self.previous and in_market(self.previous[0]):
            last, state, run, mono = self.previous
            span = row["mono"] - mono
            if (run == row["run"] and 0 < span <= 45
                    and abs((at - last).total_seconds() - span) < 1):
                self.seconds[state] += min(span, (last.replace(hour=15, minute=30, second=0,
                                                             microsecond=0) - last).total_seconds())
        self.previous = (at, row["block"] or "eligible", row["run"], row["mono"])

    def append(self, row):
        if self.root is None:
            raise RuntimeError("Clock logging disabled")
        day = datetime.fromisoformat(row["at"]).astimezone(IST).date().isoformat()
        path = self.root / (day + ".jsonl")
        self.root.mkdir(parents=True, exist_ok=True)
        if day != self.day:
            self.slots, self.seconds, self.samples, self.invalid = {}, Counter(), 0, 0
            self.previous = None
            self.day = day
            try:
                if path.exists():
                    with path.open(encoding="utf-8", errors="replace") as src:
                        for line in src:
                            if line.strip():
                                try:
                                    self._apply(json.loads(line))
                                except (ValueError, KeyError, TypeError):
                                    self.invalid += 1
            except OSError:
                self.day = None
                raise
        # Isolate a torn final record after an abrupt stop.
        payload = json.dumps(row, allow_nan=False, separators=(",", ":")).encode()
        with path.open("a+b") as dst:
            if dst.tell():
                dst.seek(-1, 2)
                if dst.read(1) != b"\n":
                    dst.write(b"\n")
            dst.write(payload + b"\n")
        self._apply(row)
        return self.summary(datetime.fromisoformat(row["at"]))

    def summary(self, at):
        local = at.astimezone(IST)
        hm = local.strftime("%H:%M")
        start = local.replace(hour=9, minute=15, second=0, microsecond=0)
        elapsed = max(0, min(22500, (local - start).total_seconds()))
        return dict(day=self.day, samples=self.samples, invalid_records=self.invalid,
                    checks={s: self.slots.get(s, "missed" if hm > s else "pending") for s in SLOTS},
                    seconds={k: round(v, 1) for k, v in self.seconds.items()},
                    unknown_s=round(max(0, elapsed - sum(self.seconds.values())), 1))
