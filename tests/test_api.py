"""最小 REST / WebSocket 集成测试。"""

from __future__ import annotations

import asyncio
import shutil

import pytest

from product_service.keys import CTX
from product_service.recorder import ffprobe_duration, resolve_executable
from tests.conftest import make_client, run

try:
    from aiortc import RTCPeerConnection, RTCSessionDescription

    HAS_AIORTC = True
except Exception:  # pragma: no cover
    RTCPeerConnection = None  # type: ignore[assignment]
    RTCSessionDescription = None  # type: ignore[assignment]
    HAS_AIORTC = False


def test_health_bootstrap_and_index(cfg):
    """健康检查、首页资源版本和最小 bootstrap。"""

    async def scenario():
        async with make_client(cfg) as client:
            response = await client.get("/api/health")
            assert response.status == 200
            payload = (await response.json())["data"]
            version = payload["asset_version"]
            assert version

            html = await (await client.get("/")).text()
            assert f'name="psp-asset-version" content="{version}"' in html
            assert f"/js/main.js?v={version}" in html

            boot = (await (await client.get("/api/bootstrap")).json())["data"]
            assert boot["app"]["name"] == "测试设备"
            assert [item["source_id"] for item in boot["sources"]] == ["camera:test"]
            assert boot["defaults"]["default_alias"] == "default_media"

    run(scenario())


def test_snapshot_formats_and_media(cfg):
    """三种快照格式和媒体下载。"""

    async def scenario():
        async with make_client(cfg) as client:
            response = await client.post("/api/sources/open", json={"source_id": "camera:test"})
            assert response.status == 200

            signatures = {"JPEG": b"\xff\xd8\xff", "PNG": b"\x89PNG\r\n\x1a\n", "BMP": b"BM"}
            for fmt in ("JPEG", "PNG", "BMP"):
                response = await client.post(
                    "/api/snapshots",
                    json={"source_id": "camera:test", "format": fmt, "alias": "default_media"},
                )
                assert response.status == 201, await response.text()
                data = (await response.json())["data"]
                assert "task_id" not in data
                content = await client.get(f"/api/media/{data['file_id']}/content")
                body = await content.read()
                assert body.startswith(signatures[fmt]), fmt
                assert data["media"]["width"] == 320
                assert data["media"]["height"] == 240

    run(scenario())


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")
def test_continuous_recording_single_file(cfg):
    """连续录制输出单个 MP4，停止后可 Range 下载。"""

    async def scenario():
        async with make_client(cfg) as client:
            assert (
                await client.post("/api/sources/open", json={"source_id": "camera:test"})
            ).status == 200
            response = await client.post(
                "/api/recordings",
                json={"source_id": "camera:test", "alias": "default_media", "segment_seconds": 0},
            )
            assert response.status == 201, await response.text()
            recording = (await response.json())["data"]
            assert recording["segment_seconds"] == 0
            await asyncio.sleep(2.5)

            response = await client.post(
                "/api/recordings/stop", json={"recording_id": recording["recording_id"]}
            )
            assert response.status == 200, await response.text()
            result = (await response.json())["data"]
            assert result["state"] == "COMPLETED"
            assert result["segments"] == 1
            assert result["files"]

            media_dir = cfg.storage.aliases["default_media"].path
            output = media_dir / f"{recording['recording_id']}.mp4"
            assert output.exists() and output.stat().st_size > 0
            probed = ffprobe_duration(resolve_executable("ffprobe"), output)
            if probed is not None:
                assert abs(result["duration_s"] - probed) < 1.0

            file_id = result["files"][0]["file_id"]
            content = await client.get(
                f"/api/media/{file_id}/content", headers={"Range": "bytes=0-99"}
            )
            assert content.status == 206
            assert content.headers["Content-Length"] == "100"
            assert len(await content.read()) == 100

            download = await client.get(f"/api/media/{file_id}/content?download=1")
            assert download.status == 200
            assert download.headers.get("Content-Disposition", "").startswith("attachment")

    run(scenario())


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")
def test_orphan_recording_recovery(cfg):
    """遗留 rec_*.mp4 应被登记为可回放的 INCOMPLETE 会话。"""

    async def scenario():
        async with make_client(cfg) as client:
            assert (
                await client.post("/api/sources/open", json={"source_id": "camera:test"})
            ).status == 200
            response = await client.post(
                "/api/recordings",
                json={"source_id": "camera:test", "alias": "default_media", "segment_seconds": 0},
            )
            recording = (await response.json())["data"]
            await asyncio.sleep(1.8)
            await client.post("/api/recordings/stop", json={"recording_id": recording["recording_id"]})

            media_dir = cfg.storage.aliases["default_media"].path
            source_file = media_dir / f"{recording['recording_id']}.mp4"
            assert source_file.exists()
            orphan_id = "rec_0123456789"
            shutil.copyfile(source_file, media_dir / f"{orphan_id}.mp4")

            ctx = client.server.app[CTX]
            summary = ctx.recordings.recover_orphans()
            assert summary["registered"] >= 1
            assert any(item["recording_id"] == orphan_id for item in summary["recordings"])
            second = ctx.recordings.recover_orphans()
            assert second["registered"] == 0

    run(scenario())


@pytest.mark.skipif(not HAS_AIORTC, reason="需要 aiortc")
def test_webrtc_offer_streams_frames(cfg):
    """WebRTC 信令建立连接并收到一帧。"""

    async def wait_ice(pc, timeout=3.0):
        if pc.iceGatheringState == "complete":
            return
        loop = asyncio.get_running_loop()
        future = loop.create_future()

        @pc.on("icegatheringstatechange")
        def _on_change():
            if pc.iceGatheringState == "complete" and not future.done():
                future.set_result(None)

        await asyncio.wait_for(future, timeout)

    async def scenario():
        async with make_client(cfg) as client:
            assert (
                await client.post("/api/sources/open", json={"source_id": "camera:test"})
            ).status == 200
            pc = RTCPeerConnection()
            try:
                pc.addTransceiver("video", direction="recvonly")
                offer = await pc.createOffer()
                await pc.setLocalDescription(offer)
                await wait_ice(pc)
                response = await client.post(
                    "/api/sources/camera%3Atest/webrtc/offer",
                    json={"sdp": pc.localDescription.sdp, "type": "offer"},
                )
                assert response.status == 200, await response.text()
                answer = (await response.json())["data"]
                await pc.setRemoteDescription(
                    RTCSessionDescription(sdp=answer["sdp"], type=answer["type"])
                )
                frame = await asyncio.wait_for(pc.getReceivers()[0].track.recv(), timeout=15)
                assert frame.width == 320 and frame.height == 240
                closed = await client.delete(f"/api/webrtc/{answer['session_id']}")
                assert closed.status == 200
                assert (await closed.json())["data"]["closed"] is True
            finally:
                await pc.close()

    run(scenario())


def test_websocket_and_removed_endpoints(cfg):
    """WebSocket 无需登录；旧登录/设置/文件/任务/日志接口已删除。"""

    async def scenario():
        async with make_client(cfg) as client:
            ws = await client.ws_connect("/api/ws")
            hello = await ws.receive_json(timeout=5)
            assert hello["type"] == "hello"
            assert "source.summary" in hello["topics"]
            await ws.close()

            for method, path, body in [
                ("GET", "/api/files", None),
                ("GET", "/api/tasks", None),
                ("GET", "/api/settings", None),
                ("GET", "/api/logs", None),
                ("GET", "/api/auth/me", None),
                ("POST", "/api/raw-usb", {"duration_s": 1}),
            ]:
                response = await client.request(method, path, json=body)
                assert response.status == 404, (method, path, response.status)

    run(scenario())
