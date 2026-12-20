"""Single local launcher. Observe healthy processes, never kill or replace a live worker."""

import json
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psutil

ROOT = Path(__file__).resolve().parents[1]
FRONT = ROOT.parent / "frontend"
LOG = ROOT / "logs"
STATUS = LOG / "workspace.json"
PAUSE = LOG / "pause-recovery"
PORTS = {
    8000: "Original",
    8018: "Improved",
    8022: "Shadow",
    8020: "Monitor",
    8021: "Strategy Lab",
    8023: "Intelligence",
    3000: "Dashboard",
}
RESEARCH = (8020, 8021, 8023)
MODULES = {
    8000: "uvicorn",
    8018: "scripts.forward_trial",
    8022: "scripts.momentum_shadow",
    8020: "scripts.observer",
    8021: "scripts.strategy_lab",
    8023: "scripts.intelligence",
}
FILES = {8018: "forward_data/comparison.sqlite3", 8022: "shadow_data/momentum.sqlite3"}
URL = "http://127.0.0.1:"


def now():
    return datetime.now(timezone.utc).isoformat()


def listening(port):
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def dependencies():
    return all(listening(p) for p in (5432, 6379))


def valid(p, d):
    if p == 3000:
        return "<title>Nifty Scalper</title>" in d
    if not isinstance(d, dict):
        return False
    if p == 8000:
        return "readiness" in d and "feed_connected" in d
    if p == 8018:
        return "state" in d and "account" not in d
    if p == 8022:
        return d.get("account") == "momentum-shadow"
    if p == 8020:
        return "alerts" in d
    return d.get("service") == ("strategy-lab" if p == 8021 else "intelligence")


def probe(p):
    path = "/" if p == 3000 else "/health" if p in (8000, 8021) else "/status"
    try:
        r = httpx.get(URL + str(p) + path, trust_env=False, timeout=5)
        r.raise_for_status()
        data = r.text if p == 3000 else r.json()
        if not valid(p, data):
            return "Unexpected service"
        if p == 8000 and (
            data.get("status") != "ok"
            or data.get("redis") != "ok"
            or not data.get("session_valid")
            or not data.get("feed_connected")
        ):
            return "Check feed or database"
        if p in (8018, 8022, 8023, 8020):
            if not data.get("updated"):
                return "Waiting for snapshot"
            if time.time() - datetime.fromisoformat(data["updated"]).timestamp() > (
                120 if p in (8020, 8023) else 45
            ):
                return "Stale heartbeat"
            if p in (8018, 8022) and data.get("state") not in (
                "Monitoring",
                "Waiting for weekday session",
            ):
                return "Check paper controls"
            if data.get("alerts"):
                return "Review alerts"
        return "Ready"
    except (httpx.HTTPError, ValueError, TypeError):
        return "No response"


def owners():
    return {
        c.laddr.port: c.pid
        for c in psutil.net_connections(kind="tcp")
        if c.status == "LISTEN"
        and c.laddr.port in PORTS
        and c.laddr.ip in ("127.0.0.1", "0.0.0.0", "::")
    }


def ours(p, pid):
    try:
        proc = psutil.Process(pid)
        if Path(proc.cwd()) != (FRONT if p == 3000 else ROOT):
            return False
        if p == 3000:
            return proc.name().lower() in ("node.exe", "node")
        args = proc.cmdline()
        return (MODULES[p] in args and (p != 8000 or "app.main:app" in args)) or (
            p in RESEARCH and "scripts.research_service" in args
        )
    except psutil.Error:
        return False


def launch(port, combined=False):
    if port == 3000:
        args = [
            "node",
            "node_modules/next/dist/bin/next",
            "dev",
            "-H",
            "127.0.0.1",
            "-p",
            "3000",
        ]
    else:
        args = [
            sys.executable,
            "-X",
            "utf8",
            "-u",
            "-m",
            "scripts.research_service" if combined else MODULES[port],
        ]
        if port == 8000:
            args.extend(["app.main:app", "--host", "127.0.0.1", "--port", "8000"])
    with (LOG / f"workspace-{port}.log").open("ab") as stream:
        proc = subprocess.Popen(
            args,
            cwd=FRONT if port == 3000 else ROOT,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=stream,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    if port == 8000:
        (LOG / "backend.pid").write_text(str(proc.pid))
    return proc


class Supervisor:
    def __init__(self):
        self.pending = {}
        self.tracked = {}
        self.history = {p: [] for p in PORTS}
        self.events = []
        self.blocked = set()

    def reconcile(self, listeners, states, db_ok, paused, at):
        result = {}
        for p, label in PORTS.items():
            pid = listeners.get(p)
            state = states.get(p, "Offline")
            child = self.pending.get(p)
            if p in listeners:
                if not pid or not ours(p, pid) or state == "Unexpected service":
                    state = "Port conflict"
                    self.blocked.add(p)
                else:
                    self.tracked[p] = psutil.Process(pid)
                    self.pending.pop(p, None)
                    self.blocked.discard(p)
            elif child and child.poll() is None:
                state = "Starting"
            elif p in self.tracked and self.tracked[p].is_running():
                state = "Listener unavailable"
            elif p in self.blocked or listening(p):
                state = "Port conflict"
            elif paused or PAUSE.exists():
                state = "Recovery paused"
            elif p in FILES and not (ROOT / FILES[p]).is_file():
                state = "Ledger missing"
            elif not db_ok or (
                p != 8000
                and (
                    result["Original"]["status"] == "Port conflict"
                    or states.get(8000) not in ("Ready", "Check feed or database")
                )
            ):
                state = "Waiting for dependencies"
            else:
                ports = (
                    RESEARCH
                    if p == 8020
                    and not any(
                        k in listeners
                        or (k in self.pending and self.pending[k].poll() is None)
                        or k in self.blocked
                        or (k in self.tracked and self.tracked[k].is_running())
                        for k in RESEARCH
                    )
                    else (p,)
                )
                attempts = [x for x in self.history[p] if at - x < 900]
                if len(attempts) >= 3 or (attempts and at - attempts[-1] < 30):
                    state = "Restart backoff"
                else:
                    for k in ports:
                        self.history[k] = [
                            x for x in self.history[k] if at - x < 900
                        ] + [at]
                    try:
                        proc = launch(p, len(ports) > 1)
                    except OSError:
                        result[label] = {
                            "status": "Launch failed",
                            "pid": None,
                            "starts": len(attempts) + 1,
                        }
                        continue
                    for k in ports:
                        self.pending[k] = proc
                    state = "Starting"
                    self.events.append(
                        {
                            "at": now(),
                            "action": "Started",
                            "name": "Research" if len(ports) > 1 else label,
                            "pid": proc.pid,
                        }
                    )
            result[label] = {
                "status": state,
                "pid": pid,
                "starts": len([x for x in self.history[p] if at - x < 900]),
            }
        return result


def supervise():
    LOG.mkdir(exist_ok=True)
    with socket.socket() as lock, ThreadPoolExecutor(max_workers=7) as pool:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            lock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            lock.bind(("127.0.0.1", 8024))
        except OSError:
            return
        worker = Supervisor()
        while True:
            try:
                listeners = owners()
                states = dict(zip(listeners, pool.map(probe, listeners), strict=True))
                # Recheck after HTTP timeouts. Never treat a slow endpoint as a crash.
                latest = owners()
                if latest != listeners:
                    time.sleep(1)
                    continue
                db_ok = dependencies()
                paused = PAUSE.exists()
                services = worker.reconcile(
                    listeners, states, db_ok, paused, time.monotonic()
                )
                worker.events = worker.events[-12:]
                data = {
                    "pid": os.getpid(),
                    "updated": now(),
                    "paused": paused,
                    "dependencies": db_ok,
                    "services": services,
                    "events": worker.events[-12:],
                }
                tmp = STATUS.with_suffix(".tmp")
                tmp.write_text(json.dumps(data), encoding="utf8")
                tmp.replace(STATUS)
            except (OSError, psutil.Error, ValueError) as exc:
                print(now(), type(exc).__name__, str(exc), flush=True)
            time.sleep(3 if len(worker.pending) else 15)


if __name__ == "__main__":
    supervise()
