"""进程内事件总线（WebSocket 状态推送）。"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, field
from typing import Any

PUBLIC = "public"
DEVELOPER = "developer"


@dataclass
class Event:
    """事件实体：主题、载荷、来源、时间戳与递增序号。"""

    topic: str
    payload: dict[str, Any]
    scope: str = PUBLIC
    source: str = "service"
    ts: float = field(default_factory=time.time)
    seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        """转为可 JSON 序列化的事件字典。"""
        return {
            "topic": self.topic,
            "scope": self.scope,
            "source": self.source,
            "ts": self.ts,
            "seq": self.seq,
            "payload": self.payload,
        }


class EventBus:
    """线程安全进程内事件总线：订阅队列 + 有界投递。"""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue] = set()
        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._seq = 0

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """绑定 asyncio 事件循环。"""
        self._loop = loop

    def subscribe(self, *, maxsize: int = 200) -> asyncio.Queue:
        """创建有界队列并登记订阅。"""
        queue: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        with self._lock:
            self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        """移除队列订阅。"""
        with self._lock:
            self._subscribers.discard(queue)

    @property
    def subscriber_count(self) -> int:
        """当前订阅者数量。"""
        with self._lock:
            return len(self._subscribers)

    def publish(
        self,
        topic: str,
        payload: dict[str, Any] | None = None,
        *,
        scope: str = PUBLIC,
        source: str = "service",
    ) -> Event:
        """递增序号并投递事件；已绑定循环时线程安全投递。"""
        with self._lock:
            self._seq += 1
            event = Event(
                topic=topic,
                payload=payload or {},
                scope=scope,
                source=source,
                seq=self._seq,
            )
            loop = self._loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(self._deliver, event)
            except RuntimeError:
                self._deliver(event)
        else:
            self._deliver(event)
        return event

    def _deliver(self, event: Event) -> None:
        """投递到全部订阅者；队列满时丢弃最旧事件。"""
        with self._lock:
            targets = list(self._subscribers)
        for queue in targets:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    queue.put_nowait(event)
                except asyncio.QueueFull:
                    pass
