"""SnapshotService：取最新帧并编码为 JPEG / PNG / BMP。"""

from __future__ import annotations

import asyncio
import io
from typing import Any

from PIL import Image

from .config import AppConfig
from .errors import AppError, ErrorCode, storage_error
from .events import PUBLIC, EventBus
from .storage import StorageManager
from .utils import new_id, now_iso, to_iso

try:
    import numpy as np  # type: ignore
except Exception:
    np = None  # type: ignore


_FORMAT_EXT = {"JPEG": "jpg", "PNG": "png", "BMP": "bmp"}
_FORMAT_PIL = {"JPEG": "JPEG", "PNG": "PNG", "BMP": "BMP"}


def encode_frame(image: Any, fmt: str, *, quality: int = 90) -> bytes:
    """BGR ndarray -> 目标格式字节流。"""
    if np is None:
        raise storage_error("缺少 numpy，无法编码图像", ErrorCode.DEPENDENCY_MISSING)
    if image is None:
        raise AppError(504, ErrorCode.FRAME_TIMEOUT, "没有可用的视频帧")
    fmt = fmt.upper()
    if fmt not in _FORMAT_PIL:
        raise AppError(422, ErrorCode.UNSUPPORTED_FORMAT, f"不支持的单帧格式: {fmt}")

    rgb = image[:, :, ::-1]
    pil_image = Image.fromarray(rgb)
    buffer = io.BytesIO()
    if fmt == "JPEG":
        pil_image.save(buffer, format="JPEG", quality=quality, optimize=True)
    elif fmt == "PNG":
        pil_image.save(buffer, format="PNG", compress_level=6)
    else:
        pil_image.save(buffer, format="BMP")
    data = buffer.getvalue()
    if len(data) < 16:
        raise storage_error("图像编码结果异常", ErrorCode.STORAGE_UNAVAILABLE)
    return data


class SnapshotService:
    """等待可解码帧、编码并通过存储层异步落盘。"""

    def __init__(
        self,
        cfg: AppConfig,
        pool,
        storage: StorageManager,
        bus: EventBus,
    ) -> None:
        self._cfg = cfg
        self._pool = pool
        self._storage = storage
        self._bus = bus

    def validate_format(self, fmt: str) -> str:
        """校验快照格式。"""
        fmt = fmt.upper()
        if fmt not in _FORMAT_EXT:
            raise AppError(422, ErrorCode.UNSUPPORTED_FORMAT, f"不支持的单帧格式: {fmt}")
        return fmt

    async def capture(
        self,
        *,
        source_id: str,
        fmt: str,
        alias: str,
        timeout_s: float | None,
    ) -> dict[str, Any]:
        """执行一次截屏：等待帧、编码、落盘、登记并发布事件。"""
        fmt = self.validate_format(fmt)
        timeout = timeout_s if timeout_s is not None else self._cfg.rtsp.snapshot_timeout_s

        session = self._pool.ensure(source_id)
        frame = await asyncio.to_thread(session.wait_for_frame, timeout)
        if frame is None:
            raise AppError(
                504,
                ErrorCode.FRAME_TIMEOUT,
                f"等待 {source_id} 视频帧超时",
                {"timeout_s": timeout},
            )

        save_id = new_id("save", 10)
        captured_at = now_iso()
        data = await asyncio.to_thread(
            encode_frame, frame.image, fmt, quality=max(70, self._cfg.rtsp.jpeg_quality)
        )
        if len(data) > 64 * 1024 * 1024:
            raise storage_error("单帧文件过大", ErrorCode.PAYLOAD_TOO_LARGE)

        filename = f"snap_{save_id}_{frame.index:06d}.{_FORMAT_EXT[fmt]}"
        metadata = {"save_id": save_id, "captured_at": captured_at, "codec": frame.codec}
        record = await asyncio.to_thread(
            self._storage.write_bytes,
            alias,
            filename,
            data,
            kind="SNAPSHOT",
            format=fmt.lower(),
            source_id=source_id,
            width=frame.width,
            height=frame.height,
            frame_no=frame.index,
            metadata=metadata,
        )

        result = {
            "save_id": save_id,
            "file_id": record["file_id"],
            "filename": record["filename"],
            "format": fmt,
            "size_bytes": record["size_bytes"],
            "captured_at": captured_at,
            "media": {
                "width": frame.width,
                "height": frame.height,
                "frame_no": frame.index,
                "timestamp": round(frame.ts, 3),
                "timestamp_iso": to_iso(frame.ts),
                "codec": frame.codec,
                "source_id": source_id,
            },
        }
        self._bus.publish(
            "snapshot.saved",
            {k: result[k] for k in ("save_id", "file_id", "filename", "format", "size_bytes", "captured_at")},
            scope=PUBLIC,
            source="SnapshotService",
        )
        return result
