"""当前接口的请求模型（Pydantic v2）。"""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9:_.\-]{0,63}$"
ALIAS_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,31}$"


class StrictModel(BaseModel):
    """严格基类：禁止未声明字段并去除字符串首尾空白。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class SnapshotFormat(str, Enum):
    """允许的单帧保存格式。"""

    JPEG = "JPEG"
    PNG = "PNG"
    BMP = "BMP"


class SourceOpenRequest(StrictModel):
    """打开数据源请求。"""

    source_id: str = Field(pattern=ID_PATTERN)


class SnapshotRequest(StrictModel):
    """截屏请求。"""

    source_id: str | None = Field(default=None, pattern=ID_PATTERN)
    format: SnapshotFormat = SnapshotFormat.JPEG
    alias: str = Field(default="default_media", pattern=ALIAS_PATTERN)
    timeout_s: float | None = Field(default=None, ge=0.2, le=30.0)


class RecordStartRequest(StrictModel):
    """开始录屏请求。"""

    source_id: str | None = Field(default=None, pattern=ID_PATTERN)
    alias: str = Field(default="default_media", pattern=ALIAS_PATTERN)
    segment_seconds: int | None = Field(default=None, ge=0, le=600)

    @field_validator("segment_seconds")
    @classmethod
    def _segment_seconds(cls, value: int | None) -> int | None:
        """0 = 连续录制；其余必须是 2–600 秒。"""
        if value is not None and 0 < value < 2:
            raise ValueError("segment_seconds 必须为 0 或 2–600 秒")
        return value


class RecordStopRequest(StrictModel):
    """停止录屏请求。"""

    recording_id: str = Field(pattern=ID_PATTERN)


class WebRtcOfferRequest(StrictModel):
    """浏览器发来的 SDP offer。"""

    sdp: str = Field(min_length=1, max_length=200_000)
    type: Literal["offer"] = "offer"


def validation_details(exc: Any) -> list[dict[str, Any]]:
    """把 Pydantic ValidationError 压缩成字段级错误。"""
    details: list[dict[str, Any]] = []
    for error in exc.errors():
        loc = ".".join(str(part) for part in error.get("loc", ()))
        details.append({"field": loc or "body", "message": error.get("msg", "invalid value")})
    return details
