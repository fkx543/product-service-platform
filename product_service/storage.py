"""MediaStorageManager：目录别名、配额、文件登记与生命周期。

职责严格限定为“快照与视频文件”，不管理配置、数据库与日志。
所有写入走同一把锁，保证“配额检查 -> 落盘 -> 登记”原子化，避免并发录制把磁盘写爆。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from .config import AliasConfig, StorageConfig
from .db import Registry
from .errors import ErrorCode, AppError, not_found, storage_error
from .events import PUBLIC, EventBus
from .utils import new_id
from .utils import format_bytes, guess_mime, now_iso, safe_filename, size_human_kb


@dataclass
class StorageUsage:
    """存储用量快照：总字节、配额、百分比、磁盘余量与别名明细。"""
    total_bytes: int  # 已用总字节数
    quota_bytes: int  # 配额字节数
    percent: float  # 配额使用百分比
    disk_free_bytes: int  # 磁盘剩余字节
    disk_total_bytes: int  # 磁盘总字节
    aliases: dict[str, dict[str, Any]]  # 各别名用量明细
    file_count: int  # 文件总数

    def to_dict(self) -> dict[str, Any]:
        """转为 API 输出结构，附人类可读单位与告警标记。"""
        return {
            "total_bytes": self.total_bytes,
            "total_human": format_bytes(self.total_bytes),
            "quota_bytes": self.quota_bytes,
            "quota_gb": round(self.quota_bytes / (1024**3), 2),
            "percent": round(self.percent, 1),
            "warn": self.percent >= 85.0,
            "disk_free_bytes": self.disk_free_bytes,
            "disk_free_gb": round(self.disk_free_bytes / (1024**3), 2),
            "disk_total_gb": round(self.disk_total_bytes / (1024**3), 2),
            "file_count": self.file_count,
            "aliases": self.aliases,
        }


class StorageManager:
    """媒体存储管理：目录别名、配额/磁盘保护、原子写入、登记与保留期清理。"""
    def __init__(self, cfg: StorageConfig, registry: Registry, bus: EventBus) -> None:
        """注入配置、仓库与事件总线。"""
        self._cfg = cfg  # 存储配置
        self._registry = registry  # 数据仓库
        self._bus = bus  # 事件总线
        self._lock = threading.RLock()  # 写入与删除锁
        self._warned = False  # 是否已发容量告警
        self._last_cleanup = 0.0  # 上次清理时间戳

    # ------------------------------------------------------------------
    # 初始化 / 目录
    # ------------------------------------------------------------------
    def initialize(self) -> None:
        """创建根目录与别名目录，并清理上次异常退出遗留的过期临时文件。"""
        self._cfg.root.mkdir(parents=True, exist_ok=True)
        # 逐个别名建目录
        for alias in self._cfg.aliases.values():
            alias.path.mkdir(parents=True, exist_ok=True)
        # 清理上次异常退出遗留的临时文件
        cutoff = time.time() - 3600  # 临时文件过期阈值
        # 逐个别名清理临时文件
        for alias in self._cfg.aliases.values():
            for entry in alias.path.glob("*.tmp"):  # 待检查的临时文件
                try:
                    if entry.stat().st_mtime < cutoff:
                        entry.unlink(missing_ok=True)
                except OSError:
                    pass

    @property
    def config(self) -> StorageConfig:
        """暴露存储配置。"""
        return self._cfg

    def alias(self, name: str) -> AliasConfig:
        """按名称取别名配置；未知别名抛 422。"""
        # 别名配置
        alias = self._cfg.aliases.get(name)
        if alias is None:
            raise AppError(422, ErrorCode.VALIDATION_ERROR, f"未知的目录别名: {name}", {"alias": name})
        return alias

    # ------------------------------------------------------------------
    # 路径与容量
    # ------------------------------------------------------------------
    def _alias_path(self, alias_name: str) -> Path:
        """返回别名对应的物理目录。"""
        return self.alias(alias_name).path

    def path_for_rel(self, rel_path: str) -> Path:
        """把登记路径解析为绝对路径，并阻止越出存储根。"""
        storage_root = self._cfg.root.resolve()  # 存储根绝对路径
        candidate = (storage_root / rel_path).resolve()  # 解析后的目标路径
        # 解析后必须仍位于存储根内，防止 ../ 路径穿越
        if storage_root not in candidate.parents and candidate != storage_root:
            raise storage_error("非法文件路径", ErrorCode.STORAGE_UNAVAILABLE)
        return candidate

    def _build_rel_path(self, alias_name: str, filename: str) -> str:
        """生成安全文件名并解析为存储根内相对路径，阻止路径穿越。"""
        alias_path = self._alias_path(alias_name).resolve()  # 别名目录绝对路径
        target = (alias_path / safe_filename(filename)).resolve()  # 目标文件绝对路径
        if alias_path not in target.parents:
            raise storage_error("非法文件名", ErrorCode.STORAGE_UNAVAILABLE)
        try:
            relative = target.relative_to(self._cfg.root.resolve())  # 相对存储根路径
        except ValueError as exc:  # 路径越界异常
            raise storage_error("文件不在存储根目录内", ErrorCode.STORAGE_UNAVAILABLE) from exc
        return relative.as_posix()

    def disk_status(self) -> dict[str, Any]:
        """返回存储根所在磁盘的可用/总量与使用率。"""
        usage = shutil.disk_usage(self._cfg.root)  # 磁盘用量信息
        return {
            "free_bytes": usage.free,
            "total_bytes": usage.total,
            "free_gb": round(usage.free / (1024**3), 2),
            "total_gb": round(usage.total / (1024**3), 2),
            "used_percent": round((usage.used / usage.total) * 100, 1) if usage.total else 0.0,
        }

    def usage(self) -> StorageUsage:
        """聚合数据库用量、别名明细与磁盘状态，生成 StorageUsage。"""
        by_alias = self._registry.usage_by_alias()  # 各别名用量统计
        total = 0  # 已用总字节数
        # 别名用量明细
        detail: dict[str, Any] = {}
        file_count = 0  # 文件总数
        # 逐个别名汇总
        for alias in self._cfg.aliases.values():
            info = by_alias.get(alias.name, {"count": 0, "bytes": 0})  # 该别名用量
            total += int(info["bytes"])
            file_count += int(info["count"])
            detail[alias.name] = {
                "count": int(info["count"]),
                "bytes": int(info["bytes"]),
                "human": format_bytes(int(info["bytes"])),
                "retention_days": alias.retention_days,
            }
        quota_bytes = int(self._cfg.quota_gb * (1024**3))  # 配额总字节数
        disk = self.disk_status()  # 磁盘状态
        percent = (total / quota_bytes * 100.0) if quota_bytes else 0.0  # 配额使用百分比
        return StorageUsage(
            total_bytes=total,
            quota_bytes=quota_bytes,
            percent=percent,
            disk_free_bytes=int(disk["free_bytes"]),
            disk_total_bytes=int(disk["total_bytes"]),
            aliases=detail,
            file_count=file_count,
        )

    def ensure_capacity(self, additional_bytes: int = 0) -> None:
        """写入前检查配额与最小磁盘余量，不足则拒绝。"""
        # 先看逻辑配额，再看物理磁盘余量；任一不足都拒绝写入
        usage = self.usage()  # 当前用量快照
        if usage.total_bytes + additional_bytes > usage.quota_bytes:
            raise storage_error(
                "媒体存储配额不足，请清理文件或由开发人员调整配额",
                ErrorCode.STORAGE_QUOTA_EXCEEDED,
            )
        min_free = int(self._cfg.min_free_gb * (1024**3))  # 最小磁盘余量
        if usage.disk_free_bytes - additional_bytes < min_free:
            raise storage_error(
                "磁盘可用空间低于安全阈值，已拒绝写入",
                ErrorCode.STORAGE_UNAVAILABLE,
            )

    # ------------------------------------------------------------------
    # 写入 / 登记
    # ------------------------------------------------------------------
    def write_bytes(
        self,
        alias_name: str,
        filename: str,
        data: bytes,
        *,
        kind: str,
        format: str | None = None,
        source_id: str | None = None,
        recording_id: str | None = None,
        segment_index: int | None = None,
        duration_s: float | None = None,
        width: int | None = None,
        height: int | None = None,
        frame_no: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """在锁内完成容量检查、临时文件 fsync、原子替换与登记；返回文件记录。"""
        alias = self.alias(alias_name)  # 目标别名配置
        alias.path.mkdir(parents=True, exist_ok=True)
        safe_name = safe_filename(filename)  # 安全文件名
        rel_path = self._build_rel_path(alias_name, safe_name)  # 相对登记路径
        target = (self._cfg.root / rel_path).resolve()  # 目标文件路径
        digest = hashlib.sha256(data).hexdigest()  # 内容 SHA-256
        # 配额检查、fsync 与登记必须在同一把锁内完成，避免并发写入突破配额
        with self._lock:
            self.ensure_capacity(len(data))
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(target.suffix + ".tmp")  # 临时文件路径
            # 写入并落盘临时文件
            with tmp.open("wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
            # 文件登记记录
            record = self._register(
                alias_name=alias_name,
                filename=safe_name,
                rel_path=rel_path,
                kind=kind,
                format=format,
                size_bytes=len(data),
                sha256=digest,
                source_id=source_id,
                recording_id=recording_id,
                segment_index=segment_index,
                duration_s=duration_s,
                width=width,
                height=height,
                frame_no=frame_no,
                metadata=metadata,
            )
            self._after_write(record)
            return record

    def adopt_file(
        self,
        alias_name: str,
        filepath: Path,
        *,
        kind: str,
        format: str | None = None,
        source_id: str | None = None,
        recording_id: str | None = None,
        segment_index: int | None = None,
        duration_s: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """登记由 ffmpeg 直接写入别名目录的分片文件。"""

        alias = self.alias(alias_name)  # 目标别名配置
        target = Path(filepath).resolve()  # 分片文件路径
        if alias.path.resolve() not in target.parents:
            raise storage_error("录制分片不在目标目录内", ErrorCode.STORAGE_UNAVAILABLE)
        size = target.stat().st_size  # 分片字节数
        rel_path = target.relative_to(self._cfg.root.resolve()).as_posix()  # 相对存储路径
        with self._lock:
            # 分片已由 ffmpeg 写入磁盘，此处不再做配额拒绝，
            # 否则会产生“文件存在但未登记”的孤儿文件；配额保护在录制过程中执行。
            # 文件登记记录
            record = self._register(
                alias_name=alias_name,
                filename=target.name,
                rel_path=rel_path,
                kind=kind,
                format=format or target.suffix.lstrip("."),
                size_bytes=size,
                sha256=None,
                source_id=source_id,
                recording_id=recording_id,
                segment_index=segment_index,
                duration_s=duration_s,
                width=None,
                height=None,
                frame_no=None,
                metadata=metadata,
            )
            self._after_write(record)
            return record

    def _register(self, **fields: Any) -> dict[str, Any]:
        """统一补齐 file_id、时间与大小后写入数据库。"""
        # 调用方使用 alias_name 以强调入参语义，落库字段名统一为 alias
        if "alias_name" in fields:
            fields["alias"] = fields.pop("alias_name")
        # 待登记的文件记录
        record = {
            "file_id": new_id("file", 12),
            "created_at": now_iso(),
            "size_kb": size_human_kb(fields["size_bytes"]),
            **fields,
        }
        self._registry.insert_file(record)
        return record

    def _after_write(self, record: dict[str, Any]) -> None:
        """发布 file.created，并在跨过告警阈值时发布一次 storage.warning。"""
        usage = self.usage()  # 当前用量快照
        self._bus.publish(
            "file.created",
            {
                "file_id": record["file_id"],
                "filename": record["filename"],
                "kind": record["kind"],
                "size_bytes": record["size_bytes"],
                "created_at": record["created_at"],
            },
            scope=PUBLIC,
            source="MediaStorageManager",
        )
        if usage.percent >= self._cfg.warn_percent and not self._warned:
            self._warned = True
            self._bus.publish(
                "storage.warning",
                {
                    "level": "WARNING",
                    "message": f"媒体存储使用率已达 {usage.percent:.1f}%",
                    "usage": usage.to_dict(),
                },
                scope=PUBLIC,
                source="MediaStorageManager",
            )
        elif usage.percent < self._cfg.warn_percent - 5:
            self._warned = False

    # ------------------------------------------------------------------
    # 查询 / 删除
    # ------------------------------------------------------------------
    def get_file(self, file_id: str) -> dict[str, Any]:
        """读取文件并补充存在性、MIME 与类型信息。"""
        record = self._registry.get_file(file_id)  # 文件记录
        if record is None:
            raise not_found("文件不存在", ErrorCode.FILE_NOT_FOUND)
        path = self.path_for_rel(record["rel_path"])  # 物理文件路径
        # 富化后的记录
        enriched = dict(record)
        enriched["size_kb"] = size_human_kb(record["size_bytes"])
        enriched["exists"] = path.exists()
        enriched["mime"] = guess_mime(record["filename"])
        enriched["is_image"] = record["kind"] == "SNAPSHOT"
        enriched["is_video"] = record["kind"] == "VIDEO" or record["filename"].endswith((".mp4", ".webm"))
        return enriched

    def list_files(
        self,
        *,
        limit: int = 100,
        kind: str | None = None,
        alias: str | None = None,
        search: str | None = None,
        recording_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """返回富化后的文件列表。"""
        records = self._registry.list_files(
            limit=limit,
            kind=kind,
            alias=alias,
            search=search,
            recording_id=recording_id,
        )
        result: list[dict[str, Any]] = []
        for record in records:
            item = dict(record)
            item["size_kb"] = size_human_kb(record["size_bytes"])
            item["mime"] = guess_mime(record["filename"])
            item["is_image"] = record["kind"] == "SNAPSHOT"
            item["is_video"] = record["kind"] == "VIDEO" or record["filename"].endswith((".mp4", ".webm"))
            result.append(item)
        return result

    def delete_file(self, file_id: str) -> dict[str, Any]:
        """在锁内删除物理文件并软删除登记，随后发布 file.deleted。"""
        record = self._registry.get_file(file_id)  # 文件记录
        if record is None:
            raise not_found("文件不存在", ErrorCode.FILE_NOT_FOUND)
        path = self.path_for_rel(record["rel_path"])  # 物理文件路径
        # 先删物理文件再软删除记录；物理删除失败则不标记，避免出现“已删除但仍占盘”
        with self._lock:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:  # 删除失败异常
                raise storage_error(f"删除文件失败: {exc}") from exc
            self._registry.mark_file_deleted(file_id)
        self._bus.publish(
            "file.deleted",
            {"file_id": file_id, "filename": record["filename"], "kind": record["kind"]},
            scope=PUBLIC,
            source="MediaStorageManager",
        )
        return record

    def delete_files(self, file_ids: Iterable[str]) -> dict[str, Any]:
        """批量删除，逐项收集成功与失败而不中断。"""
        # 删除成功 ID 与失败明细
        deleted, errors = [], []
        # 逐个删除
        for file_id in file_ids:
            try:
                deleted.append(self.delete_file(file_id)["file_id"])
            except AppError as exc:  # 删除失败异常
                errors.append({"file_id": file_id, "error": exc.message, "code": exc.code})
        return {"deleted": deleted, "errors": errors}

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def cleanup_retention(self, *, force: bool = False) -> dict[str, Any]:
        """按别名保留天数清理过期媒体文件。"""

        now = datetime.now().astimezone()  # 当前本地时间
        if not force and time.time() - self._last_cleanup < 3600:
            return {"skipped": True, "deleted": 0}
        self._last_cleanup = time.time()
        # 已删除文件 ID
        deleted: list[str] = []
        # 逐个别名按保留期删除；单个失败只跳过，不阻断其他文件清理
        for alias in self._cfg.aliases.values():
            cutoff = now - timedelta(days=alias.retention_days)  # 保留期截止时间
            # 候选文件记录
            records = self._registry.list_files(limit=1000, alias=alias.name)
            # 逐个判断是否过期
            for record in records:
                try:
                    created = datetime.fromisoformat(record["created_at"])  # 文件创建时间
                except ValueError:
                    continue
                if created <= cutoff:
                    try:
                        self.delete_file(record["file_id"])
                        deleted.append(record["file_id"])
                    except AppError:
                        continue
        return {"skipped": False, "deleted": len(deleted), "file_ids": deleted}


