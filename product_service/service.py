"""ProductServicePort：最小业务编排。

当前只保留视频数据源、截屏和连续录屏。登录、角色权限、设置、日志、
诊断、硬件命令、raw_usb 和任务查询接口均已移除。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from .config import AppConfig
from .db import Registry
from .errors import AppError, ErrorCode, not_found
from .events import PUBLIC, EventBus
from .frame_sources import SourceRegistry
from .playback import PlaybackService
from .recorder import RecordingManager
from .rtsp_pool import RtspClientPool
from .snapshot import SnapshotService
from .storage import StorageManager
from .webrtc import WebRtcPreviewManager


class ProductServicePort:
    """产品命令门面：只编排 RTSP 打开、截屏、连续录屏。"""

    def __init__(
        self,
        *,
        cfg: AppConfig,
        bus: EventBus,
        registry: Registry,
        storage: StorageManager,
        sources: SourceRegistry,
        pool: RtspClientPool,
        snapshots: SnapshotService,
        recordings: RecordingManager,
        playback: PlaybackService,
        webrtc: WebRtcPreviewManager,
    ) -> None:
        self.cfg = cfg
        self.bus = bus
        self.registry = registry
        self.storage = storage
        self.sources = sources
        self.pool = pool
        self.snapshots = snapshots
        self.recordings = recordings
        self.playback = playback
        self.webrtc = webrtc
        self.started_at = time.time()

    # ------------------------------------------------------------------
    # 数据源
    # ------------------------------------------------------------------
    def list_sources(self) -> list[dict[str, Any]]:
        """返回页面可见的数据源描述。"""
        items = self.sources.list_descriptions()
        states = {state["source_id"]: state for state in self.pool.states()}
        for item in items:
            state = states.get(item["source_id"])
            item["state"] = state["state"] if state else "IDLE"
            item["connected"] = bool(state and state["connected"])
            item["active_recording"] = self.recordings.active_for_source(item["source_id"])
        return items

    def default_source(self) -> str:
        """返回默认 RTSP 源；配置无效时回退到第一个 RTSP 源。"""
        preferred = self.cfg.source(self.cfg.device.default_source)
        if preferred is not None:
            return preferred.id
        for spec in self.cfg.sources:
            if spec.kind == "rtsp":
                return spec.id
        if self.cfg.sources:
            return self.cfg.sources[0].id
        raise not_found("没有可用的数据源", ErrorCode.SOURCE_NOT_FOUND)

    async def open_source(self, *, source_id: str) -> dict[str, Any]:
        """打开 RTSP 源，等待首帧后返回状态。"""
        active = self.recordings.active_for_source(source_id)
        if active is not None:
            raise AppError(
                409,
                ErrorCode.RECORDING_ALREADY_ACTIVE,
                "正在录制，请先停止录制再重连 RTSP 地址",
                {"recording_id": active["recording_id"]},
            )
        spec = self.sources.get(source_id)
        try:
            session = self.pool.ensure(source_id)
            await asyncio.to_thread(session.wait_for_frame, 2.0)
            state = session.snapshot()
            result = {
                "source_id": source_id,
                "label": spec.label,
                "kind": spec.kind,
                "state": state["state"],
                "connected": state["connected"],
                "mode": state["mode"],
                "url": self.sources.effective_url(spec) if spec.kind == "rtsp" else None,
            }
            self.bus.publish(
                "source.summary",
                session.summary(),
                scope=PUBLIC,
                source="ProductServicePort",
            )
            return result
        except AppError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise AppError(500, ErrorCode.INTERNAL_ERROR, f"打开数据源失败: {exc}") from exc

    # ------------------------------------------------------------------
    # 截屏 / 录屏
    # ------------------------------------------------------------------
    async def take_snapshot(
        self,
        *,
        source_id: str,
        fmt: str,
        alias: str,
        timeout_s: float | None,
    ) -> dict[str, Any]:
        """从当前最新帧编码一张图片并登记。"""
        return await self.snapshots.capture(
            source_id=source_id,
            fmt=fmt,
            alias=alias,
            timeout_s=timeout_s,
        )

    def start_recording(
        self,
        *,
        source_id: str,
        alias: str,
        segment_seconds: int | None,
    ) -> dict[str, Any]:
        """启动服务端连续录屏。"""
        spec = self.sources.get(source_id)
        return self.recordings.start(
            source=spec,
            alias=alias,
            segment_seconds=segment_seconds,
        )

    async def stop_recording(self, *, recording_id: str) -> dict[str, Any]:
        """停止录制并等待文件收尾。"""
        return await asyncio.to_thread(self.recordings.stop, recording_id)
