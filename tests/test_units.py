"""核心单元测试：请求模型、Range、文件名安全、RTSP 地址和存储配额。"""

from __future__ import annotations

import pytest

from product_service.config import SourceConfig
from product_service.db import Registry
from product_service.errors import AppError, ErrorCode
from product_service.events import EventBus
from product_service.frame_sources import SourceRegistry
from product_service.schemas import RecordStartRequest, SnapshotRequest
from product_service.storage import StorageManager
from product_service.utils import parse_range_header, safe_filename


def test_snapshot_and_record_schema_defaults():
    """省略 source_id 时由 API 使用默认源；非法 ID 必须拒绝。"""
    snapshot = SnapshotRequest.model_validate({})
    recording = RecordStartRequest.model_validate({})
    assert snapshot.source_id is None
    assert recording.source_id is None
    assert SnapshotRequest.model_validate({"source_id": "rtsp:cam"}).source_id == "rtsp:cam"
    with pytest.raises(ValueError):
        SnapshotRequest.model_validate({"source_id": "bad id!"})


def test_range_header_parsing():
    """Range 解析覆盖开区间、后缀区间、越界与多段/非法单位。"""
    assert parse_range_header(None, 1000) is None
    assert parse_range_header("bytes=0-99", 1000) == (0, 99)
    assert parse_range_header("bytes=900-", 1000) == (900, 999)
    assert parse_range_header("bytes=-100", 1000) == (900, 999)
    assert parse_range_header("bytes=0-99999", 1000) == (0, 999)
    with pytest.raises(ValueError):
        parse_range_header("bytes=1000-", 1000)
    with pytest.raises(ValueError):
        parse_range_header("bytes=0-1,4-5", 1000)
    with pytest.raises(ValueError):
        parse_range_header("items=0-1", 1000)


def test_safe_filename_blocks_traversal():
    """文件名清洗必须剥离路径分隔符与 ..，同时保留扩展名。"""
    assert safe_filename("../../etc/passwd") == "passwd"
    assert safe_filename("..\\..\\windows\\system32\\x.dll") == "x.dll"
    assert safe_filename("正常 快照.JPG").endswith(".jpg")
    assert "/" not in safe_filename("a/b/c.jpg")
    assert "\\" not in safe_filename("a\\b\\c.jpg")


def test_source_registry_persists_rtsp_override(cfg):
    """服务端保存的 RTSP 地址应在重启后仍生效。"""
    cfg.sources.append(
        SourceConfig(
            id="rtsp:persist",
            label="持久化测试",
            kind="rtsp",
            url="rtsp://config.local/original",
        )
    )
    spec = cfg.source("rtsp:persist")
    assert spec is not None

    first = SourceRegistry(cfg)
    first.set_url("rtsp:persist", "rtsp://192.168.20.50:8554/live")

    second = SourceRegistry(cfg)
    assert second.effective_url(spec) == "rtsp://192.168.20.50:8554/live"
    assert (cfg.storage_root / "rtsp_sources.json").exists()


def test_storage_traversal_and_quota(cfg):
    """路径穿越被清洗；超配额写入被拒绝。"""
    registry = Registry(cfg.db_path)
    storage = StorageManager(cfg.storage, registry, EventBus())
    storage.initialize()

    record = storage.write_bytes(
        "default_media", "../../evil.jpg", b"abc", kind="SNAPSHOT", width=1, height=1
    )
    assert record["filename"] == "evil.jpg"
    assert (cfg.storage.aliases["default_media"].path / "evil.jpg").exists()

    cfg.storage.quota_gb = 0.000001
    with pytest.raises(AppError) as exc:
        storage.write_bytes("default_media", "too_big.bin", b"x" * 50_000, kind="SNAPSHOT")
    assert exc.value.code == ErrorCode.STORAGE_QUOTA_EXCEEDED.value


def test_rtsp_pusher_command_has_single_ffmpeg_executable():
    """推流命令只能出现一个 ffmpeg 可执行文件。"""
    from tools.rtsp_camera_pusher import build_command

    command = build_command(
        r"C:\ffmpeg\bin\ffmpeg.exe",
        "Windows",
        "Integrated Camera",
        "rtsp://127.0.0.1:8554/cam",
        "640x480",
        30,
        "4M",
    )
    assert command[0] == r"C:\ffmpeg\bin\ffmpeg.exe"
    assert command.count(r"C:\ffmpeg\bin\ffmpeg.exe") == 1
    assert command[-1] == "rtsp://127.0.0.1:8554/cam"
    assert "video=Integrated Camera" in command
    assert command[command.index("-rtsp_transport") + 1] == "udp"
