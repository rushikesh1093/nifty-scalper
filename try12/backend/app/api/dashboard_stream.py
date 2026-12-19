"""Read-only dashboard subscriptions. Releases Redis even when no prices arrive."""
import asyncio

import redis.asyncio as aioredis
from fastapi import WebSocket, WebSocketDisconnect

from app.core.config import settings


async def relay(websocket: WebSocket, *channels: str, heartbeat: bool = False):
    async def disconnect():
        while True:
            if (await websocket.receive())["type"] == "websocket.disconnect":
                return

    async def forward(pubsub):
        async for message in pubsub.listen():
            if message["type"] == "message":
                await websocket.send_text(message["data"])

    async def ping():
        while True:
            await asyncio.sleep(20)
            await websocket.send_text('{"ping":1}')

    async with aioredis.from_url(settings.REDIS_URL, encoding="utf-8", decode_responses=True) as client:
        async with client.pubsub() as pubsub:
            await pubsub.subscribe(*channels)
            tasks = [asyncio.create_task(disconnect()), asyncio.create_task(forward(pubsub))]
            if heartbeat:
                tasks.append(asyncio.create_task(ping()))
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            except WebSocketDisconnect:
                pass
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
