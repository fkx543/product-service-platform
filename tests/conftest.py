"""pytest 共享夹具：临时存储 + 合成摄像头。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import numpy as np
import pytest

from product_service.app import create_app
from product_service.config import AliasConfig, SourceConfig, load_config


@pytest.fixture()
def cfg(tmp_path: Path, monkeypatch):
    """构造指向临时目录的配置，并用 NumPy 黑帧替代真实摄像头。"""

    config = load_config()
    root = tmp_path / "storage"
    config.storage.root = root
    config.storage.quota_gb = 8.0
    config.storage.aliases = {
        "default_media": AliasConfig(name="default_media", path=root / "media", retention_days=30),
    }
    config.recorder.segment_seconds = 2
    config.recorder.min_segment_seconds = 2
    config.network.discovery = False
    config.device.name = "测试设备"

    class FakeCapture:
        """测试用摄像头：返回合成的 NumPy 帧。"""

        def __init__(self, *_args, **_kwargs):
            self._opened = True
            self._index = 0

        def isOpened(self):
            return self._opened

        def set(self, *_args):
            return True

        def read(self):
            self._index += 1
            frame = np.zeros((240, 320, 3), dtype=np.uint8)
            frame[:, :, 1] = self._index % 255
            return True, frame

        def release(self):
            self._opened = False

    import product_service.frame_sources as frame_sources

    monkeypatch.setattr(frame_sources.cv2, "VideoCapture", FakeCapture)

    config.sources = [
        SourceConfig(
            id="camera:test",
            label="测试摄像头",
            kind="camera",
            width=320,
            height=240,
            fps=10,
        )
    ]
    config.device.default_source = "camera:test"
    return config


@asynccontextmanager
async def make_client(config):
    """启动完整 aiohttp 应用并返回测试客户端。"""
    from aiohttp.test_utils import TestClient, TestServer

    server = TestServer(create_app(config))
    client = TestClient(server)
    await client.start_server()
    try:
        yield client
    finally:
        await client.close()


def run(coro):
    """在同步测试函数中执行协程。"""
    return asyncio.run(coro)
