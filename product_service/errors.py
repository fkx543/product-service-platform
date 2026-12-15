"""统一业务错误模型与 HTTP 错误构造器。"""

from __future__ import annotations

from enum import Enum
from typing import Any


class ErrorCode(str, Enum):
    """当前 API 使用的错误码。"""
    # 通用请求
    VALIDATION_ERROR = "VALIDATION_ERROR"
    NOT_FOUND = "NOT_FOUND"
    CONFLICT = "CONFLICT"
    UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
    PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"

    # 媒体 / 设备
    SOURCE_NOT_FOUND = "SOURCE_NOT_FOUND"
    SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
    POOL_EXHAUSTED = "POOL_EXHAUSTED"
    FRAME_TIMEOUT = "FRAME_TIMEOUT"
    RECORDING_NOT_FOUND = "RECORDING_NOT_FOUND"
    RECORDING_ALREADY_ACTIVE = "RECORDING_ALREADY_ACTIVE"
    RECORDING_NOT_ACTIVE = "RECORDING_NOT_ACTIVE"
    STORAGE_QUOTA_EXCEEDED = "STORAGE_QUOTA_EXCEEDED"
    STORAGE_UNAVAILABLE = "STORAGE_UNAVAILABLE"
    FILE_NOT_FOUND = "FILE_NOT_FOUND"
    DEPENDENCY_MISSING = "DEPENDENCY_MISSING"

    # 服务端
    INTERNAL_ERROR = "INTERNAL_ERROR"


class AppError(Exception):
    """可安全暴露给客户端的业务异常。"""

    def __init__(
        self,
        status: int,
        code: ErrorCode | str,
        message: str,
        details: Any = None,
        *,
        request_id: str | None = None,
    ) -> None:
        """构造业务异常并保存 HTTP 状态、错误码、消息、详情与请求 ID。"""
        super().__init__(message)
        # HTTP 状态码
        self.status = status
        # 规范化后的错误码字符串
        self.code = code.value if isinstance(code, ErrorCode) else code
        # 可展示的错误消息
        self.message = message
        # 附加详情；可为空
        self.details = details
        # 关联请求 ID，便于日志排查
        self.request_id = request_id

    def to_dict(self, request_id: str | None = None) -> dict[str, Any]:
        """输出对外错误结构；仅在有值时才包含 details 与 request_id。"""
        # 基础错误结构
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details is not None:
            err["details"] = self.details
        # 优先使用本次请求的 ID
        rid = request_id or self.request_id
        if rid:
            err["request_id"] = rid
        return err


# ---------------------------------------------------------------------------
# 语义化构造器：让业务代码只关心“发生了什么”，不关心 HTTP 状态码映射。
# ---------------------------------------------------------------------------


def not_found(message: str = "资源不存在", code: ErrorCode = ErrorCode.NOT_FOUND) -> AppError:
    """构造 404 资源不存在错误。"""
    return AppError(404, code, message)


def conflict(message: str, code: ErrorCode = ErrorCode.CONFLICT) -> AppError:
    """构造 409 冲突错误。"""
    return AppError(409, code, message)


def validation_error(message: str, details: Any = None) -> AppError:
    """构造 422 参数校验错误。"""
    return AppError(422, ErrorCode.VALIDATION_ERROR, message, details)


def dependency_missing(message: str, details: Any = None) -> AppError:
    """构造 503 依赖缺失错误。"""
    return AppError(503, ErrorCode.DEPENDENCY_MISSING, message, details)


def storage_error(message: str, code: ErrorCode = ErrorCode.STORAGE_UNAVAILABLE) -> AppError:
    """构造 507 存储/配额错误。"""
    # 507 Insufficient Storage 比 500 更准确地表达配额/空间问题
    return AppError(507, code, message)
