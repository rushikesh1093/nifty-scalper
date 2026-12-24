"""One read-only observer and intelligence process, with isolated offline jobs."""

import json
import socket
import subprocess
import sys
import threading
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Header, HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from scripts import intelligence, observer
from scripts import strategy_lab as lab

ROOT = Path(__file__).resolve().parents[1]
jobs = threading.Lock()
research = FastAPI(title="TradeMatrix | Research", docs_url=None, redoc_url=None, openapi_url=None)
research.add_middleware(
    TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"]
)
research.get("/runs")(lab.history)
research.get("/runs/{key}")(lab.fetch)


@research.get("/health")
def health():
    return {"service": "strategy-lab", "busy": jobs.locked(), "combined": True}


@research.post("/runs")
def study(q: lab.Study, x_lab: str = Header()):
    if x_lab != "offline":
        raise HTTPException(403)
    if not jobs.acquire(False):
        raise HTTPException(409, "Study in progress")
    try:
        # Keep research patches, credentials and heavy numerical work out of this process.
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "scripts.offline_job", str(lab.OUT)],
            input=q.model_dump_json(),
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf8",
            cwd=ROOT,
            timeout=1800,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        payload = json.loads(result.stdout)
        if "error" in payload:
            raise HTTPException(payload["error"], payload["detail"])
        return payload
    except (subprocess.SubprocessError, ValueError) as exc:
        raise HTTPException(503, "Offline study unavailable") from exc
    finally:
        jobs.release()


@asynccontextmanager
async def lifespan(app):
    async with observer.lifespan(observer.app), intelligence.lifespan(intelligence.app):
        yield


control = FastAPI(title="TradeMatrix | Research control", lifespan=lifespan)
services = {8020: observer.app, 8021: research, 8023: intelligence.app}


async def dispatch(scope, receive, send):
    target = control if scope["type"] == "lifespan" else services[scope["server"][1]]
    await target(scope, receive, send)


def serve():
    # Reserve every listener before touching the research stores.
    with ExitStack() as stack:
        listeners = []
        for port in services:
            sock = stack.enter_context(socket.socket())
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind(("127.0.0.1", port))
            listeners.append(sock)
        uvicorn.Server(uvicorn.Config(dispatch, access_log=False, lifespan="on")).run(
            sockets=listeners
        )


if __name__ == "__main__":
    serve()
