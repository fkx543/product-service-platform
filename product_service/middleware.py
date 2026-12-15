"""最小 HTTP 横切关注点：请求关联、错误响应与基础安全响应头。"""

from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable

from aiohttp import web

from .errors import AppError, ErrorCode
from .utils import new_id

LOGGER = logging.getLogger("product_service.http")


def _json_response(payload: dict[str, Any], status: int, request_id: str) -> web.Response:
    """统一错误 JSON 响应。"""
    return web.json_response(
        payload,
        status=status,
        dumps=lambda value: json.dumps(value, ensure_ascii=False),
        headers={"X-Request-Id": request_id, "Cache-Control": "no-store"},
    )


@web.middleware
async def request_context_middleware(request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
    """生成或透传 X-Request-Id，并写入响应头。"""
    request_id = request.headers.get("X-Request-Id") or new_id("req", 12)
    request["request_id"] = request_id
    response = await handler(request)
    if isinstance(response, web.Response):
        response.headers.setdefault("X-Request-Id", request_id)
    return response


@web.middleware
async def error_middleware(request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
    """把业务异常、HTTP 异常与未知异常统一转成 JSON 错误结构。"""
    request_id = request.get("request_id") or new_id("req", 12)
    try:
        return await handler(request)
    except AppError as exc:
        if exc.status >= 500:
            LOGGER.error("request error", extra={"request_id": request_id}, exc_info=exc)
        elif exc.status >= 400:
            LOGGER.info("request rejected: %s", exc.message, extra={"request_id": request_id})
        return _json_response(
            {"ok": False, "error": exc.to_dict(request_id), "request_id": request_id},
            exc.status,
            request_id,
        )
    except web.HTTPException as exc:
        if request.path.startswith("/api/"):
            code = ErrorCode.NOT_FOUND if exc.status == 404 else ErrorCode.VALIDATION_ERROR
            error = AppError(exc.status, code, exc.reason or "请求失败")
            return _json_response(
                {"ok": False, "error": error.to_dict(request_id), "request_id": request_id},
                exc.status,
                request_id,
            )
        raise
    except Exception as exc:  # noqa: BLE001
        LOGGER.exception("unhandled error", extra={"request_id": request_id})
        error = AppError(500, ErrorCode.INTERNAL_ERROR, "服务内部错误", {"type": exc.__class__.__name__})
        return _json_response(
            {"ok": False, "error": error.to_dict(request_id), "request_id": request_id},
            500,
            request_id,
        )


@web.middleware
async def security_headers_middleware(request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
    """添加基础安全头；静态资源强制回源校验。"""
    response = await handler(request)
    headers = response.headers
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("X-Frame-Options", "DENY")
    headers.setdefault("Referrer-Policy", "no-referrer")
    headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.path.startswith(("/js/", "/css/")) or request.path in ("/", "/index.html"):
        headers.setdefault("Cache-Control", "no-cache")
    return response
