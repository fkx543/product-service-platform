"""WebSocketHub：推送数据源与录制状态，不传输视频数据。"""

from __future__ import annotations

import asyncio
import json
import logging

from aiohttp import WSMsgType, web

from .events import EventBus
from .utils import now_iso

LOGGER = logging.getLogger("product_service.ws")

TOPICS = (
    "source.summary",
    "source.state",
    "recording.updated",
    "snapshot.saved",
    "storage.warning",
    "system.ready",
    "network.changed",
)


class WebSocketHub:
    """无登录的 WebSocket 推送中心。"""

    def __init__(self, bus: EventBus) -> None:
        self._bus = bus

    async def handle(self, request: web.Request) -> web.WebSocketResponse:
        """完成握手、订阅总线并进入推送循环。"""
        ws = web.WebSocketResponse(heartbeat=25.0, max_msg_size=128 * 1024, compress=False)
        await ws.prepare(request)

        queue = self._bus.subscribe()
        await ws.send_json(
            {
                "type": "hello",
                "ts": now_iso(),
                "topics": list(TOPICS),
                "heartbeat_s": 25,
            }
        )

        sender = asyncio.create_task(self._sender(ws, queue))
        try:
            async for message in ws:
                if message.type == WSMsgType.TEXT:
                    self._handle_client_message(ws, message.data)
                elif message.type == WSMsgType.ERROR:
                    break
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            sender.cancel()
            try:
                await sender
            except (asyncio.CancelledError, Exception):
                pass
            self._bus.unsubscribe(queue)
        return ws

    async def _sender(self, ws: web.WebSocketResponse, queue: asyncio.Queue) -> None:
        """独立发送协程：20 秒无事件发心跳。"""
        try:
            while not ws.closed:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=20.0)
                except asyncio.TimeoutError:
                    await ws.send_json({"type": "heartbeat", "ts": now_iso()})
                    continue
                await ws.send_json({"type": "event", **event.to_dict()})
        except (ConnectionResetError, asyncio.CancelledError):
            return
        except Exception:  # pragma: no cover
            LOGGER.debug("websocket sender stopped", exc_info=True)

    def _handle_client_message(self, ws: web.WebSocketResponse, raw: str) -> None:
        """兼容 ping；其余客户端消息忽略。"""
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return
        if payload.get("action") == "ping":
            asyncio.create_task(ws.send_json({"type": "pong", "ts": now_iso()}))
