"""媒体 HTTP Range 下载。"""

from __future__ import annotations

from dataclasses import dataclass, field
from email.utils import formatdate
from pathlib import Path
from typing import Iterator

from .errors import ErrorCode, not_found
from .storage import StorageManager
from .utils import guess_mime, parse_range_header

_CHUNK = 256 * 1024


@dataclass
class StreamPlan:
    """一次媒体流响应计划。"""

    status: int
    filepath: Path
    start: int
    end: int
    size: int
    content_type: str
    filename: str
    is_download: bool = False
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def content_length(self) -> int:
        """本次响应的字节数。"""
        return max(0, self.end - self.start + 1)

    def iter_chunks(self) -> Iterator[bytes]:
        """按 256KB 分块读取指定区间。"""
        remaining = self.content_length
        with self.filepath.open("rb") as handle:
            handle.seek(self.start)
            while remaining > 0:
                chunk = handle.read(min(_CHUNK, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk


class PlaybackService:
    """只负责给录屏/截屏文件生成 HTTP Range 响应。"""

    def __init__(self, storage: StorageManager) -> None:
        self._storage = storage

    def plan_stream(
        self,
        file_id: str,
        *,
        range_header: str | None,
        download: bool = False,
        inline: bool = False,
    ) -> StreamPlan:
        """根据 Range 头生成 200/206/416 响应计划。"""
        record = self._storage.get_file(file_id)
        path = self._storage.path_for_rel(record["rel_path"])
        if not path.exists():
            raise not_found("媒体文件已丢失", ErrorCode.FILE_NOT_FOUND)
        stat = path.stat()
        size = stat.st_size
        content_type = guess_mime(record["filename"])
        base_headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, max-age=60",
            "ETag": f'"{size:x}-{int(stat.st_mtime_ns):x}"',
            "Last-Modified": formatdate(stat.st_mtime, usegmt=True),
            "X-File-Id": record["file_id"],
        }
        if download:
            base_headers["Content-Disposition"] = f'attachment; filename="{record["filename"]}"'
        elif inline:
            base_headers["Content-Disposition"] = f'inline; filename="{record["filename"]}"'

        if range_header:
            try:
                parsed = parse_range_header(range_header, size)
            except ValueError:
                return StreamPlan(
                    status=416,
                    filepath=path,
                    start=0,
                    end=-1,
                    size=size,
                    content_type=content_type,
                    filename=record["filename"],
                    is_download=download,
                    headers={**base_headers, "Content-Range": f"bytes */{size}"},
                )
            assert parsed is not None
            start, end = parsed
            return StreamPlan(
                status=206,
                filepath=path,
                start=start,
                end=end,
                size=size,
                content_type=content_type,
                filename=record["filename"],
                is_download=download,
                headers={**base_headers, "Content-Range": f"bytes {start}-{end}/{size}"},
            )

        return StreamPlan(
            status=200,
            filepath=path,
            start=0,
            end=size - 1,
            size=size,
            content_type=content_type,
            filename=record["filename"],
            is_download=download,
            headers=base_headers,
        )
