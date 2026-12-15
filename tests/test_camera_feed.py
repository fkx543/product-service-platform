"""摄像头接入配置生成测试：推流、拉流、凭据和错误分支。"""

from __future__ import annotations

import pytest

from product_service.camera_feed import (
    CameraFeedConfig,
    render_mediamtx_config,
    write_mediamtx_config,
)


def test_push_mode_opens_rtsp_and_requires_publish_credentials():
    """推流模式监听所有网卡，并只给摄像头发布 /cam 权限。"""
    cfg = CameraFeedConfig(
        mode="push",
        push_username="camera-a",
        push_password="secret",
        push_allow_ips=("192.168.20.50",),
    )
    text = render_mediamtx_config(cfg)
    assert 'rtspAddress: "0.0.0.0:8554"' in text
    assert "source: publisher" in text
    assert 'user: "camera-a"' in text
    assert 'pass: "secret"' in text
    assert 'ips: ["192.168.20.50"]' in text
    assert "action: publish" in text
    assert "action: read" in text


def test_pull_mode_uses_camera_credentials_and_local_listener():
    """拉流模式由 MediaMTX 主动连接摄像头，产品服务仍读本机 /cam。"""
    cfg = CameraFeedConfig(
        mode="pull",
        pull_url="rtsp://192.168.20.50:554/stream1",
        pull_username="admin",
        pull_password="p@ss",
        pull_transport="tcp",
    )
    text = render_mediamtx_config(cfg)
    assert 'rtspAddress: "127.0.0.1:8554"' in text
    assert 'source: "rtsp://admin:p%40ss@192.168.20.50:554/stream1"' in text
    assert "sourceOnDemand: true" in text
    assert "rtspTransport: tcp" in text
    assert "publisher" not in text


def test_push_mode_rejects_anonymous_without_ip_allowlist():
    """匿名发布必须限制来源 IP，避免任意设备占用 /cam。"""
    cfg = CameraFeedConfig(mode="push", push_allow_anonymous=True)
    with pytest.raises(ValueError, match="allow_ips"):
        render_mediamtx_config(cfg)


def test_pull_mode_requires_rtsp_url():
    """拉流模式必须给出摄像头 RTSP 地址。"""
    cfg = CameraFeedConfig(mode="pull")
    with pytest.raises(ValueError, match="pull.url"):
        render_mediamtx_config(cfg)


def test_write_config_creates_backup(tmp_path):
    """覆盖已有 MediaMTX 配置时保留 .bak，写入内容完整。"""
    output = tmp_path / "mediamtx.yml"
    output.write_text("old: true\n", encoding="utf-8")
    cfg = CameraFeedConfig(mode="push", push_password="secret")
    text = render_mediamtx_config(cfg)
    write_mediamtx_config(text, output)
    assert output.read_text(encoding="utf-8") == text
    assert output.with_suffix(".yml.bak").read_text(encoding="utf-8") == "old: true\n"
