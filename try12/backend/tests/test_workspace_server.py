"""Exercise the combined ASGI listeners on temporary ports with no trading connections."""

import asyncio
import socket
from contextlib import ExitStack, asynccontextmanager

import httpx
import uvicorn

from scripts import research_service as r


def test_combined_http(monkeypatch, tmp_path):
    @asynccontextmanager
    async def offline(app):
        app.state.data = {
            "updated": "test",
            "label": "observer" if app is r.observer.app else "centre",
        }
        yield

    monkeypatch.setattr(r.observer, "lifespan", offline)
    monkeypatch.setattr(r.intelligence, "lifespan", offline)
    monkeypatch.setattr(r.lab, "OUT", tmp_path)

    async def run():
        with ExitStack() as stack:
            sockets = []
            services = {}
            for target in r.services.values():
                sock = stack.enter_context(socket.socket())
                sock.bind(("127.0.0.1", 0))
                services[sock.getsockname()[1]] = target
                sockets.append(sock)
            monkeypatch.setattr(r, "services", services)
            server = uvicorn.Server(
                uvicorn.Config(
                    r.dispatch, access_log=False, lifespan="on", log_config=None
                )
            )
            task = asyncio.create_task(server.serve(sockets=sockets))
            try:
                async with asyncio.timeout(10):
                    while not server.started:
                        await asyncio.sleep(0.02)
                a, b, c = [f"http://127.0.0.1:{p}" for p in services]
                async with httpx.AsyncClient(trust_env=False) as client:
                    assert (await client.get(a + "/status")).json()[
                        "label"
                    ] == "observer"
                    assert (await client.get(b + "/health")).json()["combined"]
                    assert (await client.get(c + "/status")).json()["label"] == "centre"
                    assert (await client.get(b + "/runs")).json() == []
                    assert (await client.get(a + "/runs")).status_code == 404
            finally:
                server.should_exit = True
                await asyncio.wait_for(task, 5)

    asyncio.run(run())
