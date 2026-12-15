"""SQLite 持久化仓库。

只持久化“需要跨重启保留”的产品数据：文件登记与录制会话。
实时帧等高频数据仅保存在内存中，避免磁盘写放大。
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

from .utils import json_dumps, json_loads, now_iso

SCHEMA_VERSION = 1  # 数据库 schema 版本号

# 建表 SQL 语句
_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    file_id       TEXT PRIMARY KEY,
    alias         TEXT NOT NULL,
    filename      TEXT NOT NULL,
    rel_path      TEXT NOT NULL,
    kind          TEXT NOT NULL,
    format        TEXT,
    size_bytes    INTEGER NOT NULL,
    sha256        TEXT,
    source_id     TEXT,
    recording_id  TEXT,
    segment_index INTEGER,
    duration_s    REAL,
    width         INTEGER,
    height        INTEGER,
    frame_no      INTEGER,
    created_at    TEXT NOT NULL,
    deleted       INTEGER NOT NULL DEFAULT 0,
    metadata      TEXT
);
CREATE INDEX IF NOT EXISTS idx_files_created ON files(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_files_alias ON files(alias);
CREATE INDEX IF NOT EXISTS idx_files_recording ON files(recording_id);

CREATE TABLE IF NOT EXISTS recordings (
    recording_id   TEXT PRIMARY KEY,
    source_id      TEXT NOT NULL,
    alias          TEXT NOT NULL,
    state          TEXT NOT NULL,
    mode           TEXT,
    segment_seconds INTEGER,
    started_at     TEXT NOT NULL,
    stopped_at     TEXT,
    segments       INTEGER NOT NULL DEFAULT 0,
    duration_s     REAL NOT NULL DEFAULT 0,
    total_bytes    INTEGER NOT NULL DEFAULT 0,
    gap_count      INTEGER NOT NULL DEFAULT 0,
    error          TEXT,
    metadata       TEXT
);
CREATE INDEX IF NOT EXISTS idx_recordings_started ON recordings(started_at DESC);
"""


class Registry:
    """SQLite 仓库：持久化文件与录制会话；每次操作独立连接，WAL 支持并发读。"""
    def __init__(self, path: Path | str) -> None:
        """创建父目录、初始化建表锁并确保 schema 存在。"""
        self.path = Path(path)  # 数据库文件路径
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_lock = threading.Lock()  # 建表串行锁
        self._init_schema()

    # ------------------------------------------------------------------
    # 连接与建表
    # ------------------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        """新建 SQLite 连接并设置 Row 工厂、WAL、NORMAL 同步与外键。"""
        # 每次调用独立连接，避免 sqlite3 连接跨线程共享；WAL 允许读写并发
        # 本次操作使用的连接
        conn = sqlite3.connect(self.path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_schema(self) -> None:
        """在建表锁内执行幂等 schema 并推进 user_version。"""
        # 建表用连接
        with self._init_lock, self._connect() as conn:
            conn.executescript(_SCHEMA)
            # 当前 schema 版本
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version < SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    # ------------------------------------------------------------------
    # 文件
    # ------------------------------------------------------------------
    def insert_file(self, record: dict[str, Any]) -> dict[str, Any]:
        """插入一条文件登记记录并返回原记录；唯一键冲突会抛 sqlite3 错误。"""
        # 待插入的列名
        columns = (
            "file_id, alias, filename, rel_path, kind, format, size_bytes, sha256, "
            "source_id, recording_id, segment_index, duration_s, width, height, frame_no, "
            "created_at, metadata"
        )
        # 与列名对应的值
        values = (
            record["file_id"],
            record["alias"],
            record["filename"],
            record["rel_path"],
            record["kind"],
            record.get("format"),
            int(record.get("size_bytes", 0)),
            record.get("sha256"),
            record.get("source_id"),
            record.get("recording_id"),
            record.get("segment_index"),
            record.get("duration_s"),
            record.get("width"),
            record.get("height"),
            record.get("frame_no"),
            record.get("created_at") or now_iso(),
            json_dumps(record.get("metadata") or {}),
        )
        # 插入文件记录
        with self._connect() as conn:
            conn.execute(f"INSERT INTO files ({columns}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values)
        return record

    def get_file(self, file_id: str, *, include_deleted: bool = False) -> dict[str, Any] | None:
        """按 file_id 查询文件，默认过滤已删除；不存在返回 None。"""
        # 文件查询语句
        query = "SELECT * FROM files WHERE file_id = ?"
        # 查询参数：文件 ID
        params: list[Any] = [file_id]
        if not include_deleted:
            query += " AND deleted = 0"
        # 查询单个文件
        with self._connect() as conn:
            # 命中的文件行
            row = conn.execute(query, params).fetchone()
        return _file_row(row) if row else None

    def list_files(
        self,
        *,
        limit: int = 100,
        kind: str | None = None,
        alias: str | None = None,
        search: str | None = None,
        recording_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """按类型/别名/录制/文件名条件查询，按创建时间倒序限制条数。"""
        # WHERE 条件片段
        clauses = ["deleted = 0"]
        # 条件参数列表
        params: list[Any] = []
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if alias:
            clauses.append("alias = ?")
            params.append(alias)
        if recording_id:
            clauses.append("recording_id = ?")
            params.append(recording_id)
        if search:
            clauses.append("filename LIKE ?")
            params.append(f"%{search}%")
        params.append(max(1, min(limit, 1000)))
        # 列表查询语句
        query = (
            "SELECT * FROM files WHERE " + " AND ".join(clauses) + " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        )
        # 查询文件列表
        with self._connect() as conn:
            # 命中的文件行集合
            rows = conn.execute(query, params).fetchall()
        # 逐行转为文件字典
        return [_file_row(row) for row in rows]

    def mark_file_deleted(self, file_id: str) -> bool:
        """软删除文件记录（deleted=1），返回是否真的更新了一行。"""
        # 软删除文件
        with self._connect() as conn:
            # 更新结果游标
            cursor = conn.execute("UPDATE files SET deleted = 1 WHERE file_id = ? AND deleted = 0", (file_id,))
        return cursor.rowcount > 0

    def usage_by_alias(self) -> dict[str, dict[str, Any]]:
        """按别名聚合未删除文件的数量与字节数。"""
        # 统计各别名用量
        with self._connect() as conn:
            # 按别名聚合的结果
            rows = conn.execute(
                "SELECT alias, COUNT(*) AS count, COALESCE(SUM(size_bytes),0) AS bytes "
                "FROM files WHERE deleted = 0 GROUP BY alias"
            ).fetchall()
        # 别名到用量的映射
        return {
            row["alias"]: {"count": int(row["count"]), "bytes": int(row["bytes"])} for row in rows
        }

    # ------------------------------------------------------------------
    # 录制会话
    # ------------------------------------------------------------------
    def upsert_recording(self, rec: dict[str, Any]) -> None:
        """插入或更新录制会话；冲突时更新终态、统计与元数据。"""
        # 写入录制会话
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO recordings (recording_id, source_id, alias, state, mode, segment_seconds,
                                        started_at, stopped_at, segments, duration_s, total_bytes,
                                        gap_count, error, metadata)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(recording_id) DO UPDATE SET
                    state=excluded.state, stopped_at=excluded.stopped_at, segments=excluded.segments,
                    duration_s=excluded.duration_s, total_bytes=excluded.total_bytes,
                    gap_count=excluded.gap_count, error=excluded.error, metadata=excluded.metadata
                """,
                (
                    rec["recording_id"],
                    rec["source_id"],
                    rec["alias"],
                    rec["state"],
                    rec.get("mode"),
                    rec.get("segment_seconds"),
                    rec["started_at"],
                    rec.get("stopped_at"),
                    int(rec.get("segments", 0)),
                    float(rec.get("duration_s", 0.0)),
                    int(rec.get("total_bytes", 0)),
                    int(rec.get("gap_count", 0)),
                    rec.get("error"),
                    json_dumps(rec.get("metadata") or {}),
                ),
            )

    def get_recording(self, recording_id: str) -> dict[str, Any] | None:
        """按 id 读取录制会话；不存在返回 None。"""
        # 读取单个录制会话
        with self._connect() as conn:
            # 命中的录制行
            row = conn.execute("SELECT * FROM recordings WHERE recording_id = ?", (recording_id,)).fetchone()
        return _recording_row(row) if row else None

    def list_recordings(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """按开始时间倒序列出录制会话。"""
        # 查询录制列表
        with self._connect() as conn:
            # 录制会话行集合
            rows = conn.execute(
                "SELECT * FROM recordings ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
        # 逐行转为录制字典
        return [_recording_row(row) for row in rows]

# ---------------------------------------------------------------------------
# Row -> dict
# ---------------------------------------------------------------------------


def _file_row(row: sqlite3.Row) -> dict[str, Any]:
    """把 files 行转换为字典，并还原 bool 与 metadata JSON。"""
    # 文件行转成的字典
    data = dict(row)
    data.pop("public", None)  # 兼容旧库遗留列
    data["deleted"] = bool(data.get("deleted"))
    data["metadata"] = json_loads(data.get("metadata"), {})
    return data


def _recording_row(row: sqlite3.Row) -> dict[str, Any]:
    """把 recordings 行转换为字典，并解码 metadata JSON。"""
    # 录制行转成的字典
    data = dict(row)
    data.pop("actor", None)  # 兼容旧库遗留列
    data["metadata"] = json_loads(data.get("metadata"), {})
    return data


def iter_rows(rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
    """把 sqlite3.Row 序列批量转为普通字典列表。"""
    # 逐行转字典
    return [dict(row) for row in rows]
