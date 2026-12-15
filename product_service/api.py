"""最小 HTTP API：视频数据源、WebRTC、截屏、录屏、媒体下载与静态页面。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Any

from aiohttp import web
from pydantic import ValidationError

from . import __version__
from .context import ServiceContext
from .errors import AppError, ErrorCode, not_found, validation_error
from .keys import CTX, WS_HUB
from .schemas import (
    RecordStartRequest,
    RecordStopRequest,
    SnapshotRequest,
    SourceOpenRequest,
    WebRtcOfferRequest,
    validation_details,
)
from .utils import now_iso

LOGGER = logging.getLogger("product_service.api")
_WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def _ctx(request: web.Request) -> ServiceContext:
    """从 Application 中取出服务上下文。"""
    return request.app[CTX]


def _ok(request: web.Request, data: Any, status: int = 200) -> web.Response:
    """统一成功响应：ok/data/request_id，并禁止客户端缓存。"""
    return web.json_response(
        {"ok": True, "data": data, "request_id": request.get("request_id")},
        status=status,
        dumps=lambda value: json.dumps(value, ensure_ascii=False, default=str),
        headers={"Cache-Control": "no-store"},
    )


async def _parse(request: web.Request, model_cls) -> Any:
    """解析 JSON 请求体并用 Pydantic 模型校验。"""
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise validation_error("请求体必须是合法 JSON")
    if not isinstance(payload, dict):
        raise validation_error("请求体必须是 JSON 对象")
    try:
        return model_cls.model_validate(payload)
    except ValidationError as exc:
        raise AppError(422, ErrorCode.VALIDATION_ERROR, "参数校验失败", validation_details(exc))


def _asset_version() -> str:
    """静态资源指纹：JS/CSS/HTML 的路径、mtime 与大小。"""
    digest = hashlib.sha1()
    for path in sorted(_WEB_DIR.rglob("*")):
        if not path.is_file() or path.suffix not in {".js", ".css", ".html"}:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        digest.update(str(path.relative_to(_WEB_DIR)).encode("utf-8"))
        digest.update(str(stat.st_mtime_ns).encode("ascii"))
        digest.update(str(stat.st_size).encode("ascii"))
    return digest.hexdigest()[:12]


# ---------------------------------------------------------------------------
# 基础接口
# ---------------------------------------------------------------------------


async def health(request: web.Request) -> web.Response:
    """健康检查：版本、静态资源指纹与运行时间。"""
    ctx = _ctx(request)
    return web.json_response(
        {
            "ok": True,
            "data": {
                "status": "ok",
                "version": __version__,
                "asset_version": _asset_version(),
                "uptime_s": round(time.time() - ctx.service.started_at, 1),
                "time": now_iso(),
            },
        },
        headers={"Cache-Control": "no-store"},
    )


async def bootstrap(request: web.Request) -> web.Response:
    """首屏最小数据：应用信息、数据源、默认保存位置和分段秒数。"""
    ctx = _ctx(request)
    return _ok(
        request,
        {
            "app": {
                "name": ctx.cfg.device.name,
                "version": __version__,
                "model": ctx.cfg.device.model,
            },
            "sources": ctx.service.list_sources(),
            "defaults": {
                "default_source": ctx.service.default_source(),
                "default_alias": ctx.cfg.storage.default_alias,
                "segment_seconds": ctx.cfg.recorder.segment_seconds,
            },
        },
    )


# ---------------------------------------------------------------------------
# 数据源 / WebRTC
# ---------------------------------------------------------------------------


async def open_source(request: web.Request) -> web.Response:
    """打开配置中的 RTSP 数据源。"""
    ctx = _ctx(request)
    body: SourceOpenRequest = await _parse(request, SourceOpenRequest)
    result = await ctx.service.open_source(source_id=body.source_id)
    return _ok(request, result)


async def webrtc_offer(request: web.Request) -> web.Response:
    """浏览器 SDP offer -> 服务端 answer。"""
    ctx = _ctx(request)
    body: WebRtcOfferRequest = await _parse(request, WebRtcOfferRequest)
    result = await ctx.webrtc.offer(
        source_id=request.match_info["source_id"],
        sdp=body.sdp,
        sdp_type=body.type,
    )
    return _ok(request, result)


async def webrtc_close(request: web.Request) -> web.Response:
    """关闭 WebRTC 会话。"""
    session_id = request.match_info["session_id"]
    closed = await _ctx(request).webrtc.close(session_id)
    return _ok(request, {"session_id": session_id, "closed": closed})


# ---------------------------------------------------------------------------
# 截屏 / 录屏
# ---------------------------------------------------------------------------


async def snapshot(request: web.Request) -> web.Response:
    """从当前最新帧保存一张图片。"""
    ctx = _ctx(request)
    body: SnapshotRequest = await _parse(request, SnapshotRequest)
    result = await ctx.service.take_snapshot(
        source_id=body.source_id or ctx.service.default_source(),
        fmt=body.format.value,
        alias=body.alias,
        timeout_s=body.timeout_s,
    )
    return _ok(request, result, status=201)


async def start_recording(request: web.Request) -> web.Response:
    """启动连续录屏。"""
    ctx = _ctx(request)
    body: RecordStartRequest = await _parse(request, RecordStartRequest)
    result = ctx.service.start_recording(
        source_id=body.source_id or ctx.service.default_source(),
        alias=body.alias,
        segment_seconds=body.segment_seconds,
    )
    return _ok(request, result, status=201)


async def stop_recording(request: web.Request) -> web.Response:
    """停止录屏并等待文件收尾。"""
    body: RecordStopRequest = await _parse(request, RecordStopRequest)
    result = await _ctx(request).service.stop_recording(recording_id=body.recording_id)
    return _ok(request, result)


# ---------------------------------------------------------------------------
# 媒体下载
# ---------------------------------------------------------------------------


async def media_content(request: web.Request) -> web.StreamResponse:
    """按 Range 流式返回文件内容，支持下载附件。"""
    ctx = _ctx(request)
    plan = ctx.playback.plan_stream(
        request.match_info["file_id"],
        range_header=request.headers.get("Range"),
        download="download" in request.query,
        inline="download" not in request.query,
    )
    headers = dict(plan.headers)
    headers["Content-Type"] = plan.content_type
    headers["Content-Length"] = str(plan.content_length)
    headers["X-Request-Id"] = request.get("request_id", "")
    if plan.status == 416:
        return web.Response(status=416, headers=headers)
    if request.method == "HEAD":
        return web.Response(status=plan.status, headers=headers)
    response = web.StreamResponse(status=plan.status, headers=headers)
    await response.prepare(request)
    try:
        for chunk in plan.iter_chunks():
            await response.write(chunk)
        await response.write_eof()
    except (ConnectionError, asyncio.CancelledError):
        pass
    return response


# ---------------------------------------------------------------------------
# 静态资源 / WebSocket
# ---------------------------------------------------------------------------


async def websocket(request: web.Request) -> web.WebSocketResponse:
    """转交 WebSocketHub。"""
    return await request.app[WS_HUB].handle(request)


async def index(request: web.Request) -> web.StreamResponse:
    """读取首页并注入静态资源指纹。"""
    path = _WEB_DIR / "index.html"
    if not path.exists():
        raise not_found("前端资源缺失")
    version = _asset_version()
    html = path.read_text("utf-8")
    html = html.replace(
        '<meta name="psp-asset-version" content="dev" />',
        f'<meta name="psp-asset-version" content="{version}" />',
    )
    html = html.replace('href="/css/app.css"', f'href="/css/app.css?v={version}"')
    html = html.replace('src="/js/main.js"', f'src="/js/main.js?v={version}"')
    return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-cache"})


async def favicon(request: web.Request) -> web.Response:
    """返回 204，避免产生 404 噪声。"""
    return web.Response(status=204)


async def api_not_found(request: web.Request) -> web.Response:
    """未知 API 统一返回 JSON 404。"""
    raise not_found(f"接口不存在: {request.path}")


def setup_routes(app: web.Application) -> None:
    """注册最小 API、WebSocket 与静态资源路由。"""
    app.router.add_get("/api/health", health)
    app.router.add_get("/api/bootstrap", bootstrap)

    app.router.add_post("/api/sources/open", open_source)
    app.router.add_post("/api/sources/{source_id}/webrtc/offer", webrtc_offer)
    app.router.add_delete("/api/webrtc/{session_id}", webrtc_close)

    app.router.add_post("/api/snapshots", snapshot)
    app.router.add_post("/api/recordings", start_recording)
    app.router.add_post("/api/recordings/stop", stop_recording)
    app.router.add_get("/api/media/{file_id}/content", media_content)

    app.router.add_get("/api/ws", websocket)
    app.router.add_route("*", "/api/{tail:.*}", api_not_found)

    app.router.add_get("/", index)
    app.router.add_get("/index.html", index)
    app.router.add_get("/favicon.ico", favicon)
    app.router.add_static("/", _WEB_DIR, show_index=False, follow_symlinks=False)
