"""通用工具：时间、JSON、文件名安全、HTTP Range 解析。"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import time
from datetime import datetime
from pathlib import Path
from typing import Any

# 合法 ID 的字符集与长度约束
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:_.\-]{0,63}$")
# 文件名中需要替换掉的非法字符
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._\-]+")


def new_id(prefix: str, length: int = 12) -> str:
    """生成带前缀的随机十六进制 ID，长度按字节数折算。"""
    return f"{prefix}_{secrets.token_hex(length // 2)}"


def now_ts() -> float:
    """返回当前 Unix 时间戳（秒，浮点）。"""
    return time.time()


def now_iso() -> str:
    """返回带本地时区的 ISO8601 时间字符串（秒精度）。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def to_iso(ts: float | None) -> str | None:
    """把时间戳转为本地 ISO 字符串；0 或 None 返回 None。"""
    if not ts:
        return None
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def json_dumps(value: Any) -> str:
    """紧凑 JSON 序列化，保留中文并用 str 兜底不可序列化对象。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def json_loads(value: str | None, default: Any = None) -> Any:
    """宽松 JSON 解析；空值或非法内容返回 default。"""
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def clamp(value: float, minimum: float, maximum: float) -> float:
    """把数值夹到闭区间 [minimum, maximum]。"""
    return max(minimum, min(maximum, value))


def is_safe_id(value: str) -> bool:
    """判断字符串是否符合允许的 ID 字符集与长度。"""
    return bool(value) and bool(SAFE_ID_RE.match(value))


def safe_filename(name: str, *, max_length: int = 120) -> str:
    """把任意字符串收敛为安全的单段文件名。"""

    # 取最后一段文件名，兼容反斜杠路径
    base = os.path.basename(name.replace("\\", "/"))
    # 非法字符替换为下划线并去掉首尾下划线
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("_")
    if not cleaned or cleaned in (".", ".."):
        cleaned = "file"  # 兜底文件名
    # 拆分主名与扩展名
    stem, dot, ext = cleaned.rpartition(".")
    if dot and ext and len(ext) <= 10:
        # 保留扩展名，按总长度截断主名
        stem = stem.rstrip("._")[: max_length - len(ext) - 1] or "file"
        cleaned = f"{stem}.{ext.lower()}"
    else:
        # 无扩展名或扩展名过长，整体截断
        cleaned = cleaned[:max_length].strip("._") or "file"
    return cleaned


def format_bytes(value: float) -> str:
    """把字节数格式化为 B/KB/MB/GB/TB 可读文本。"""
    if value < 1024:
        return f"{value:.0f} B"
    # 依次换算到更大的单位
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024.0
        if value < 1024 or unit == "TB":
            return f"{value:.2f} {unit}"
    return f"{value:.2f} TB"


def parse_range_header(header: str | None, size: int) -> tuple[int, int] | None:
    """解析单段 Range 头。

    返回值 ``(start, end)`` 为闭区间；无 Range 返回 ``None``。
    多段 Range 或语法非法时抛 ``ValueError``（由调用方返回 416）。
    """

    if not header:
        return None
    # 去空白
    header = header.strip()
    if not header.lower().startswith("bytes="):
        raise ValueError("unsupported range unit")
    # "bytes=" 之后的区间描述
    spec = header[6:].strip()
    if "," in spec:
        raise ValueError("multiple ranges are not supported")
    if "-" not in spec:
        raise ValueError("malformed range")
    # 拆分起止偏移
    start_raw, _, end_raw = spec.partition("-")
    start_raw, end_raw = start_raw.strip(), end_raw.strip()
    try:
        if start_raw == "":
            if end_raw == "":
                raise ValueError("empty range")
            # 后缀范围：最后 N 字节
            suffix = int(end_raw)
            if suffix <= 0:
                raise ValueError("invalid suffix range")
            # 计算起点与终点
            start = max(0, size - suffix)
            end = size - 1
        else:
            # 显式起点；终点缺省为文件末尾
            start = int(start_raw)
            end = int(end_raw) if end_raw else size - 1
    except ValueError as exc:
        # exc 为区间解析失败原因
        raise ValueError("malformed range") from exc
    if start < 0 or end < start or start >= size:
        raise ValueError("range not satisfiable")
    return start, min(end, size - 1)


def guess_mime(filename: str) -> str:
    """按扩展名推断 MIME；未知类型回退 application/octet-stream。"""
    # 小写扩展名
    ext = Path(filename).suffix.lower()
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".bmp": "image/bmp",
        ".mp4": "video/mp4",
        ".webm": "video/webm",
        ".mkv": "video/x-matroska",
        ".ts": "video/mp2t",
        ".json": "application/json; charset=utf-8",
        ".raw": "application/octet-stream",
        ".bin": "application/octet-stream",
        ".txt": "text/plain; charset=utf-8",
        ".log": "text/plain; charset=utf-8",
    }.get(ext, "application/octet-stream")


def size_human_kb(size_bytes: int | float) -> float:
    """把字节数换算为保留一位小数的 KB。"""
    return round(float(size_bytes) / 1024.0, 1)


def percentile(values: list[float], pct: float) -> float:
    """计算简单百分位（最近秩法）；空列表返回 0.0。"""
    if not values:
        return 0.0
    # 排序副本，避免修改入参
    ordered = sorted(values)
    # 最近秩法对应的下标
    index = min(len(ordered) - 1, max(0, int(math.ceil(pct / 100.0 * len(ordered))) - 1))
    return ordered[index]
