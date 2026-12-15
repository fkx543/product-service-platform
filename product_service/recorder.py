"""VideoRecorder：服务端 RTSP 录制。

两种策略：
- ``remux``：RTSP 源编码兼容时用 ``ffmpeg -c copy`` 直接重封装，CPU 占用最低；
- ``encode``：本机摄像头通过原始帧管道转码为 H.264。

``segment_seconds = 0`` 时为连续录制：持续写入单个文件，手动停止后收尾登记；
``segment_seconds > 0`` 时按该时长分段，并统计缺段。两种模式都实时解析 ffmpeg
``-progress`` 输出，在录制过程中执行配额保护，结束时登记文件并更新任务状态。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import AppConfig, SourceConfig
from .db import Registry
from .errors import AppError, ErrorCode, dependency_missing, not_found
from .events import PUBLIC, EventBus
from .frame_sources import FramePacket, HAS_CV2
from .utils import new_id
from .storage import StorageManager
from .utils import format_bytes, now_iso

try:  # pragma: no cover
    import cv2  # type: ignore
except Exception:
    cv2 = None  # type: ignore


def resolve_executable(name_or_path: str) -> str | None:
    """解析可执行文件路径：含分隔符时检查存在性，否则在 PATH 中查找。"""
    if not name_or_path:
        return None
    if os.path.sep in name_or_path or (os.path.altsep and os.path.altsep in name_or_path):
        path = Path(name_or_path)  # 配置的可执行文件路径
        return str(path) if path.exists() else None
    return shutil.which(name_or_path)


# 录制文件名解析：recording_id、可选分段号与扩展名
_RECORDING_FILE_RE = re.compile(
    r"^(rec_[0-9a-f]{10})(?:_seg(\d+))?\.(mp4|mkv|webm)$",
    re.IGNORECASE,
)


def _popen_extra() -> dict[str, Any]:
    """Windows 下隐藏 ffmpeg/ffprobe 控制台窗口；其他平台无额外参数。"""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def ffprobe_duration(ffprobe_path: str | None, filepath: Path, timeout: float = 5.0) -> float | None:
    """用 ffprobe 读取媒体时长；失败或未配置返回 None。"""
    if not ffprobe_path:
        return None
    try:
        completed = subprocess.run(  # ffprobe 执行结果
            [
                ffprobe_path,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(filepath),
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            **_popen_extra(),
        )
        if completed.returncode == 0:
            return float(completed.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None


def ffmpeg_version(ffmpeg_path: str | None) -> str | None:
    """返回 ffmpeg 首行版本信息；失败返回 None。"""
    if not ffmpeg_path:
        return None
    try:
        completed = subprocess.run(  # ffmpeg 执行结果
            [ffmpeg_path, "-version"],
            capture_output=True,
            text=True,
            timeout=5,
            **_popen_extra(),
        )
        if completed.returncode == 0 and completed.stdout:
            return completed.stdout.splitlines()[0].strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return None


class RecordingSession:
    """单次录制会话：选择 remux/encode 策略、驱动 ffmpeg、解析进度、执行配额保护并收尾登记。"""
    TERMINAL_STATES = frozenset({"COMPLETED", "INCOMPLETE", "FAILED", "CANCELLED"})  # 录制终态集合

    def __init__(
        self,
        *,
        cfg: AppConfig,
        pool,
        storage: StorageManager,
        bus: EventBus,
        registry: Registry,
        source: SourceConfig,
        alias: str,
        segment_seconds: int,
        on_finished,
        source_url: str | None = None,
    ) -> None:
        """初始化会话状态、工具路径、模式与数据库行；构造时即写入 STARTING 记录。"""
        self._cfg = cfg  # 全局应用配置
        self._pool = pool  # 采集会话池
        self._storage = storage  # 存储管理器
        self._bus = bus  # 事件总线
        self._registry = registry  # 录制记录数据库
        self._source = source  # 数据源配置
        self._source_url = source_url or source.url  # 实际拉流地址
        self._alias = alias  # 落盘别名
        self._segment_seconds = segment_seconds  # 分段时长，0 为连续
        self._on_finished = on_finished  # 结束回调
        self._lock = threading.RLock()  # 状态锁
        self._stop_event = threading.Event()  # 停止信号
        self._stop_reason = ""  # 停止原因
        self._thread: threading.Thread | None = None  # 录制线程
        self._writer_thread: threading.Thread | None = None  # 帧写入线程
        self._proc: subprocess.Popen | None = None  # ffmpeg 进程
        self._state = "STARTING"  # 当前录制状态
        self._error: str | None = None  # 错误信息
        self._error_code: str | None = None  # 错误码
        self._quota_exceeded = False  # 是否超出存储配额
        self._duration = 0.0  # 已录制时长（秒）
        self._total_bytes = 0  # 已写入字节数
        self._frames = 0  # 已编码帧数
        self._fps = 0.0  # 实际帧率
        self._gap_count = 0  # 缺失分段数
        self._segments_registered = 0  # 已登记分段数
        self._stderr_tail: deque[str] = deque(maxlen=15)  # ffmpeg 错误尾部
        self._ffmpeg = resolve_executable(cfg.recorder.ffmpeg_path)  # ffmpeg 路径
        self._ffprobe = resolve_executable(cfg.recorder.ffprobe_path)  # ffprobe 路径
        self._started_ts = time.time()  # 会话创建时间
        self._last_progress_write = 0.0  # 上次进度落库时间
        self._last_quota_check = 0.0  # 上次配额检查时间
        self._mode = self._choose_mode()  # 录制策略
        self.recording_id = new_id("rec", 10)  # 录制唯一 ID
        self._row: dict[str, Any] = {  # 待落库的录制记录
            "recording_id": self.recording_id,
            "source_id": source.id,
            "alias": self._alias,
            "state": "STARTING",
            "mode": self._mode,
            "segment_seconds": segment_seconds,
            "started_at": now_iso(),
            "stopped_at": None,
            "segments": 0,
            "duration_s": 0.0,
            "total_bytes": 0,
            "gap_count": 0,
            "error": None,
            "metadata": {"simulated": False},
        }
        self._registry.upsert_recording(self._row)

    # ------------------------------------------------------------------
    # 基本信息
    # ------------------------------------------------------------------
    def _choose_mode(self) -> str:
        """选择录制策略：RTSP 优先 remux，有 OpenCV 时 encode，否则 unavailable。"""
        if not self._ffmpeg:
            return "unavailable"
        if self._source.kind == "rtsp":
            return "remux"
        if HAS_CV2:
            return "encode"
        return "unavailable"

    @property
    def source_id(self) -> str:
        """返回数据源 ID。"""
        return self._source.id

    @property
    def alias(self) -> str:
        """返回落盘别名。"""
        return self._alias

    @property
    def state(self) -> str:
        """返回当前录制状态。"""
        with self._lock:
            return self._state

    @property
    def active(self) -> bool:
        """是否仍处于非终态。"""
        with self._lock:
            return self._state not in self.TERMINAL_STATES

    def _set_state(self, state: str) -> None:
        """状态机入口：终态不可再变更，更新后持久化并广播。"""
        with self._lock:
            if self._state in self.TERMINAL_STATES:
                return
            self._state = state  # 当前状态
            self._row["state"] = state  # 同步记录状态
        self._persist()
        self._publish()

    def _persist(self) -> None:
        """在锁内复制行快照后写入数据库，避免持锁做磁盘 IO。"""
        with self._lock:
            row = dict(self._row)  # 行数据副本
        self._registry.upsert_recording(row)

    def _event_scope(self) -> str:
        """录制事件统一公开广播；当前版本没有角色过滤。"""
        return PUBLIC

    def _publish(self) -> None:
        """以统一可见性发布 recording.updated 事件。"""
        snapshot = self.public_dict(include_files=False)  # 对外事件快照
        self._bus.publish(
            "recording.updated",
            snapshot,
            scope=self._event_scope(),
            source="VideoRecorder",
        )

    # ------------------------------------------------------------------
    # 启动
    # ------------------------------------------------------------------
    def start(self) -> None:
        """创建后台录制线程。"""
        self._thread = threading.Thread(  # 录制线程
            target=self._run,
            name=f"recorder-{self.recording_id}",
            daemon=True,
        )
        self._thread.start()

    def _run(self) -> None:
        """录制线程：按模式尝试（remux 失败回退 encode），最终必定执行收尾。"""
        try:
            attempts = [self._mode]  # 依次尝试的录制策略
            if self._mode == "remux":
                attempts.append("encode")  # 追加转码回退
            for index, mode in enumerate(attempts):  # index：尝试序号
                if self._stop_event.is_set():
                    break
                produced = self._run_mode(mode)  # 本次是否产生输出
                if produced or self._stop_event.is_set():
                    break
                if index + 1 < len(attempts):
                    self._mode = "encode"  # 回退到转码模式
                    with self._lock:
                        self._row["mode"] = "encode"  # 同步记录模式
                    self._error = self._error or "直接重封装失败，已回退到转码录制"  # 回退提示
                    self._persist()
                    self._set_state("STARTING")
        except Exception as exc:  # noqa: BLE001 - 录制线程必须收尾
            self._error = self._error or str(exc)  # 记录异常信息
            self._error_code = self._error_code or ErrorCode.INTERNAL_ERROR.value  # 记录错误码
        finally:
            self._finalize()

    # ------------------------------------------------------------------
    # ffmpeg 运行
    # ------------------------------------------------------------------
    def _output_dir(self) -> Path:
        """返回别名对应输出目录。"""
        return self._storage.alias(self._alias).path

    def _segment_pattern(self) -> str:
        """返回 ffmpeg segment 输出模板。"""
        return str(self._output_dir() / f"{self.recording_id}_seg%03d.{self._cfg.recorder.container}")

    def _output_path(self) -> Path:
        """连续录制（不分段）时的最终文件。"""

        return self._output_dir() / f"{self.recording_id}.{self._cfg.recorder.container}"

    def _output_args(self) -> list[str]:
        """构造输出参数：分段模式用 segment muxer，连续模式写单文件。"""
        seg = self._segment_seconds  # 分段时长，0 为连续
        # 分段模式交给 ffmpeg segment muxer 切分；reset_timestamps 让每段从 0 开始
        if seg > 0:
            return [
                "-f",
                "segment",
                "-segment_time",
                str(seg),
                "-reset_timestamps",
                "1",
                "-segment_start_number",
                "1",
                "-segment_format",
                self._cfg.recorder.container,
                self._segment_pattern(),
            ]
        return [
            "-avoid_negative_ts",
            "make_zero",
            str(self._output_path()),
        ]

    def _base_cmd(self, mode: str, width: int | None = None, height: int | None = None) -> list[str]:
        """构造完整 ffmpeg 命令：remux 直接 copy，encode 从 stdin 读 BGR 帧转 H.264。"""
        seg = self._segment_seconds  # 分段时长，0 为连续
        common = [  # 通用输入输出参数
            self._ffmpeg or "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-y",
            "-progress",
            "pipe:1",
            "-nostats",
        ]
        output_args = self._output_args()  # 输出参数
        if mode == "remux":
            # remux 只复制原编码不转码；-an 丢弃音频，降低 CPU 与文件体积
            transport = (self._cfg.rtsp.transport or "udp").lower()  # 传输协议
            if transport not in {"udp", "tcp"}:
                transport = "udp"  # 非法值回退 UDP
            return common + [
                "-rtsp_transport",
                transport,
                "-i",
                self._source_url,
                "-map",
                "0:v:0",
                "-c",
                "copy",
                "-an",
            ] + output_args
        # 原始帧从 stdin 读入，必须显式声明 bgr24/分辨率/帧率；zerolatency 降低延迟
        encode_args = [  # 原始帧转码参数
            "-f",
            "rawvideo",
            "-pix_fmt",
            "bgr24",
            "-s",
            f"{width}x{height}",
            "-r",
            str(max(1, int(round(self._fps or self._source.fps)))),
            "-i",
            "-",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            self._cfg.recorder.preset,
            "-tune",
            "zerolatency",
            "-pix_fmt",
            "yuv420p",
            "-b:v",
            self._cfg.recorder.video_bitrate,
        ]
        if seg > 0:
            encode_args += ["-force_key_frames", f"expr:gte(t,n_forced*{seg})"]  # 按分段强制关键帧
        else:
            # 连续录制时每 2 秒一个关键帧，便于长文件拖动定位
            gop = max(1, int(round((self._fps or self._source.fps) * 2)))  # 关键帧间隔
            encode_args += ["-g", str(gop)]  # 设置关键帧间隔
        return common + encode_args + output_args

    def _run_mode(self, mode: str) -> bool:
        """启动 ffmpeg、接入帧管道、读取进度并等待退出；返回是否产生输出。"""
        if not self._ffmpeg:
            raise dependency_missing("未找到 ffmpeg，无法录制视频", {"hint": "安装 ffmpeg 并加入 PATH"})

        first_frame: FramePacket | None = None  # 转码用的首帧
        width = height = None  # 输出分辨率
        if mode == "encode":
            if not HAS_CV2:
                raise dependency_missing("转码录制需要 opencv-python")
            session = self._pool.ensure(self._source.id)  # 采集会话
            # 等待首帧
            first_frame = session.wait_for_frame(timeout=max(6.0, self._cfg.rtsp.connect_timeout_s))
            if first_frame is None:
                raise AppError(504, ErrorCode.FRAME_TIMEOUT, "录制前等待视频帧超时")
            width, height = first_frame.width, first_frame.height  # 首帧分辨率
            fps = 0.0  # 实际采集帧率
            try:
                fps = float(session.snapshot().get("fps") or 0.0)  # 读取采集帧率
            except Exception:
                fps = 0.0  # 读取失败回退 0
            self._fps = fps if fps >= 5 else float(self._source.fps)  # 采用有效帧率
            self._row["metadata"]["width"] = width  # 记录输出宽度
            self._row["metadata"]["height"] = height  # 记录输出高度
            self._row["metadata"]["fps"] = round(self._fps, 2)  # 记录实际帧率

        cmd = self._base_cmd(mode, width, height)  # ffmpeg 命令
        with self._lock:
            self._error = None  # 清除旧错误
            self._error_code = None  # 清除旧错误码
        self._set_state("RECORDING")
        # stdout 专用于 -progress；stderr 由独立线程消费，避免管道写满阻塞 ffmpeg
        try:
            proc = subprocess.Popen(  # ffmpeg 子进程
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **_popen_extra(),
            )
        except OSError as exc:  # 启动进程失败
            raise dependency_missing(f"启动 ffmpeg 失败: {exc}") from exc

        self._proc = proc  # 保存 ffmpeg 进程
        # stderr 读取线程
        stderr_thread = threading.Thread(target=self._drain_stderr, args=(proc,), daemon=True)
        stderr_thread.start()

        if mode == "encode":
            self._writer_thread = threading.Thread(  # 原始帧写入线程
                target=self._pipe_frames,
                args=(proc, first_frame),
                name=f"recorder-frames-{self.recording_id}",
                daemon=True,
            )
            self._writer_thread.start()

        self._read_progress(proc)
        try:
            # ffmpeg 退出码
            returncode = proc.wait(timeout=max(5.0, self._cfg.recorder.stop_timeout_s))
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                returncode = proc.wait(timeout=3)  # 再次等待退出
            except subprocess.TimeoutExpired:
                proc.kill()
                returncode = -9  # 强制终止退出码
        finally:
            self._close_stdin(proc)

        if self._writer_thread is not None:
            self._writer_thread.join(timeout=3)
        stderr_thread.join(timeout=2)

        produced = self._has_output()  # 是否产生输出文件
        if returncode not in (0, 255) and not produced and not self._stop_event.is_set():
            tail = " | ".join(list(self._stderr_tail)[-3:])  # 错误尾部摘要
            self._error = f"ffmpeg 退出码 {returncode}" + (f": {tail}" if tail else "")  # 错误信息
            self._error_code = ErrorCode.RECORDING_NOT_ACTIVE.value  # 错误码
        if not produced and not self._stop_event.is_set() and self._error is None:
            tail = " | ".join(list(self._stderr_tail)[-3:])  # 错误尾部摘要
            self._error = "ffmpeg 未产生任何录制数据" + (f": {tail}" if tail else "")  # 错误信息
            self._error_code = ErrorCode.RECORDING_NOT_ACTIVE.value  # 错误码
        return produced

    def _drain_stderr(self, proc: subprocess.Popen) -> None:
        """后台持续读取 stderr 并保留尾部若干行用于诊断。"""
        stream = proc.stderr  # ffmpeg 错误输出流
        if stream is None:
            return
        for raw in iter(stream.readline, b""):  # 逐行读取
            try:
                line = raw.decode("utf-8", "replace").strip()  # 解码后的日志行
            except Exception:
                continue
            if line:
                self._stderr_tail.append(line)  # 保留错误尾部

    def _read_progress(self, proc: subprocess.Popen) -> None:
        """解析 ffmpeg -progress 键值流，更新时长、字节、帧率并周期性落库。"""
        stream = proc.stdout  # ffmpeg 进度输出流
        if stream is None:
            return
        for raw in iter(stream.readline, b""):  # 逐行读取
            try:
                line = raw.decode("utf-8", "replace").strip()  # 进度文本行
            except Exception:
                continue
            if "=" not in line:
                continue
            key, _, value = line.partition("=")  # key=value 形式
            key, value = key.strip(), value.strip()
            if key in ("out_time_ms", "out_time_us"):
                try:
                    self._duration = max(self._duration, int(value) / 1_000_000.0)  # 已录时长
                except ValueError:
                    pass
            elif key == "out_time" and ":" in value:
                parsed = _parse_hhmmss(value)  # 解析为秒数
                if parsed is not None:
                    self._duration = max(self._duration, parsed)  # 已录时长
            elif key == "total_size":
                try:
                    self._total_bytes = max(self._total_bytes, int(value))  # 已写字节数
                except ValueError:
                    pass
            elif key == "frame":
                try:
                    self._frames = max(self._frames, int(value))  # 已编码帧数
                except ValueError:
                    pass
            elif key == "fps":
                try:
                    parsed_fps = float(value)  # 解析出的帧率
                    if parsed_fps > 0:
                        self._fps = parsed_fps  # 实时帧率
                except ValueError:
                    pass
            elif key == "progress":
                self._apply_progress(force=value == "end")

    def _apply_progress(self, *, force: bool = False) -> None:
        """节流后持久化进度、发布事件并更新任务进度，同时触发配额检查。"""
        now = time.time()  # 当前时间
        if not force and now - self._last_progress_write < 1.0:
            return
        self._last_progress_write = now  # 更新落库时间
        with self._lock:
            self._row["duration_s"] = round(self._duration, 3)  # 已录时长
            self._row["total_bytes"] = self._total_bytes  # 已写字节数
            self._row["state"] = self._state  # 同步当前状态
        self._persist()
        self._publish()
        if now - self._last_quota_check >= 1.0:
            self._last_quota_check = now  # 更新检查时间
            self._check_quota()

    def _check_quota(self) -> None:
        """录制中检查内部配额/磁盘余量，越界则请求停止并记录错误。"""
        min_free = int(self._storage.config.min_free_gb * (1024**3))  # 最小剩余空间
        try:
            usage = self._storage.usage()  # 内部存储用量
        except Exception:
            return
        estimates = usage.total_bytes + self._total_bytes  # 预计占用总量
        if estimates > usage.quota_bytes:
            self._quota_exceeded = True  # 标记配额超限
            self._error = (  # 错误信息
                f"录制触发存储配额上限 ({format_bytes(estimates)} / {format_bytes(usage.quota_bytes)})，已停止录制"
            )
            self._error_code = ErrorCode.STORAGE_QUOTA_EXCEEDED.value  # 错误码
            self.request_stop("quota")
            return
        if usage.disk_free_bytes < min_free:
            self._error = "磁盘可用空间低于安全阈值，已停止录制"  # 错误信息
            self._error_code = ErrorCode.STORAGE_UNAVAILABLE.value  # 错误码
            self.request_stop("disk")

    # ------------------------------------------------------------------
    # 原始帧管道
    # ------------------------------------------------------------------
    def _pipe_frames(self, proc: subprocess.Popen, first_frame: FramePacket | None) -> None:
        """后台把订阅到的原始帧写入 ffmpeg stdin；尺寸变化时缩放。"""
        subscription = None  # 帧订阅队列
        try:
            subscription = self._pool.subscribe_frames(self._source.id, maxsize=2)  # 订阅帧队列
            frame = first_frame  # 当前待写帧
            width = first_frame.width if first_frame else 0  # 目标宽度
            height = first_frame.height if first_frame else 0  # 目标高度
            first = True  # 是否首帧
            while True:
                if frame is None:
                    if self._stop_event.is_set():
                        break
                    try:
                        frame = subscription.get(timeout=0.5)  # 等待新帧
                    except Exception:
                        if proc.poll() is not None:
                            break
                        continue
                if frame is None:
                    continue
                image = frame.image  # 当前帧图像
                if not first and image.shape[1] != width:
                    if cv2 is None:
                        break
                    image = cv2.resize(image, (width, height))  # 统一分辨率
                first = False  # 首帧已处理
                try:
                    assert proc.stdin is not None
                    proc.stdin.write(image.tobytes())
                    proc.stdin.flush()
                except (BrokenPipeError, OSError, ValueError):
                    break
                frame = None  # 清空已写帧
        finally:
            if subscription is not None:
                self._pool.unsubscribe_frames(self._source.id, subscription)
            self._close_stdin(proc)

    # ------------------------------------------------------------------
    # 停止 / 收尾
    # ------------------------------------------------------------------
    def request_stop(self, reason: str = "user") -> None:
        """请求停止：置 FINALIZING、持久化，并对 remux 发送 q 优雅退出。"""
        with self._lock:
            if self._state in self.TERMINAL_STATES:
                return
            self._stop_reason = self._stop_reason or reason  # 记录停止原因
            self._stop_event.set()
            self._state = "FINALIZING"  # 进入收尾状态
            self._row["state"] = "FINALIZING"  # 同步记录状态
            proc = self._proc  # ffmpeg 进程引用
        self._persist()
        self._publish()
        # remux 模式 stdin 是 ffmpeg 命令通道，可发送 q 优雅退出；
        # encode 模式 stdin 是原始帧管道，写入 q 会污染视频数据，只能通过 EOF 收尾。
        if proc is not None and proc.poll() is None and self._writer_thread is None:
            try:
                assert proc.stdin is not None
                proc.stdin.write(b"q\n")
                proc.stdin.flush()
            except (OSError, ValueError, AssertionError):
                pass

    def wait(self, timeout: float | None = None) -> None:
        """等待录制线程结束（默认停止超时 + 15 秒）。"""
        # 实际等待超时
        timeout = timeout if timeout is not None else self._cfg.recorder.stop_timeout_s + 15.0
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def _close_stdin(self, proc: subprocess.Popen) -> None:
        """幂等关闭 ffmpeg stdin，通知其 EOF。"""
        try:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
        except (OSError, ValueError):
            pass

    def _has_output(self) -> bool:
        """判断是否已有输出文件（分段用通配符，连续判断文件大小）。"""
        if self._segment_seconds > 0:
            return any(self._output_dir().glob(f"{self.recording_id}_seg*"))
        try:
            return self._output_path().stat().st_size > 0
        except OSError:
            return False

    def _collect_outputs(self) -> list[tuple[int | None, Path]]:
        """返回待登记文件；分段模式带序号，连续模式序号为 None。"""

        output_dir = self._output_dir()  # 输出目录
        if self._segment_seconds <= 0:
            path = self._output_path()  # 连续录制文件
            try:
                if path.stat().st_size > 0:
                    return [(None, path)]
            except OSError:
                pass
            return []
        pattern = re.compile(rf"^{re.escape(self.recording_id)}_seg(\d+)\.(\w+)$")  # 分段文件名模式
        candidates: list[tuple[int | None, Path]] = []  # 待登记文件
        for path in output_dir.glob(f"{self.recording_id}_seg*"):  # 遍历分段文件
            match = pattern.match(path.name)  # 文件名匹配结果
            if match:
                candidates.append((int(match.group(1)), path))
        candidates.sort(key=lambda item: item[0] or 0)  # 按分段号排序
        return candidates

    def _finalize(self) -> None:
        """收尾：终止进程、等待写线程、探测时长、登记文件、计算缺段并完成任务。"""
        proc = self._proc  # ffmpeg 进程引用
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=4)
            except (subprocess.SubprocessError, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
            self._close_stdin(proc)

        if self._writer_thread is not None:
            self._writer_thread.join(timeout=4)

        time.sleep(0.2)  # 等待 muxer 完成最后一次 flush（单文件模式需写入 moov）
        candidates = self._collect_outputs()  # 待登记输出文件

        registered_files: list[dict[str, Any]] = []  # 已登记文件列表
        total_bytes = 0  # 总字节数
        total_duration = 0.0  # 总时长（秒）
        indices: list[int] = []  # 已产生的分段号
        for segment_index, path in candidates:  # 分段号与文件路径
            try:
                size = path.stat().st_size  # 文件大小
            except OSError:
                continue
            duration = ffprobe_duration(self._ffprobe, path)  # 媒体时长
            if duration is None:
                if self._segment_seconds > 0:
                    duration = float(self._segment_seconds)  # 按分段时长估算
                else:
                    duration = max(self._duration, 0.0)  # 回退到已录时长
            total_bytes += size  # 累计字节数
            total_duration += duration  # 累计时长
            if segment_index is not None:
                indices.append(segment_index)
            try:
                record = self._storage.adopt_file(  # 文件登记结果
                    self._alias,
                    path,
                    kind="VIDEO",
                    format=self._cfg.recorder.container,
                    source_id=self._source.id,
                    recording_id=self.recording_id,
                    segment_index=segment_index,
                    duration_s=round(duration, 3),
                    metadata={
                        "mode": self._mode,
                        "container": self._cfg.recorder.container,
                        "continuous": self._segment_seconds <= 0,
                    },
                )
                registered_files.append(record)  # 收集登记结果
            except AppError as exc:  # 登记失败异常
                kind_text = "文件" if segment_index is None else f"分片 {segment_index}"  # 文件描述
                self._error = self._error or f"{kind_text} {path.name} 登记失败: {exc.message}"  # 登记错误
                self._error_code = self._error_code or exc.code  # 错误码

        self._segments_registered = len(registered_files)  # 已登记分段数
        gap_count = 0  # 缺失分段数
        if indices:
            expected = set(range(1, max(indices) + 1))  # 期望分段号集合
            gap_count = len(expected - set(indices))  # 缺失分段数
        self._gap_count = gap_count  # 记录缺失分段数

        if registered_files:
            if self._segment_seconds <= 0 and total_duration > 0:
                # 连续录制以 ffprobe 的实际媒体时长为准；进度时间会包含 RTSP 建链/缓冲偏差
                self._duration = total_duration  # 以实际媒体时长为准
            else:
                self._duration = max(self._duration, total_duration)  # 取较大时长
        else:
            self._duration = max(self._duration, 0.0)  # 保证时长非负

        # 收尾状态机：配额超限/无文件 -> FAILED；有缺段或部分错误 -> INCOMPLETE
        with self._lock:
            if self._quota_exceeded:
                state = "FAILED"  # 最终状态
            elif self._error and not registered_files:
                state = "FAILED"
            elif not registered_files:
                state = "FAILED"
                self._error = self._error or "录制未产生任何有效视频文件"  # 错误信息
                self._error_code = self._error_code or ErrorCode.RECORDING_NOT_ACTIVE.value  # 错误码
            elif gap_count > 0 or self._error:
                state = "INCOMPLETE"
            else:
                state = "COMPLETED"
            self._state = state  # 更新会话状态
            self._row.update(  # 写入收尾字段
                {
                    "state": state,
                    "stopped_at": now_iso(),
                    "segments": len(registered_files),
                    "duration_s": round(self._duration, 3),
                    "total_bytes": total_bytes or self._total_bytes,
                    "gap_count": gap_count,
                    "error": self._error,
                    "metadata": {
                        **self._row["metadata"],
                        "stop_reason": self._stop_reason or "eof",
                        "fps": round(self._fps, 2),
                        "frames": self._frames,
                        "stderr_tail": list(self._stderr_tail)[-5:],
                    },
                }
            )
            row = dict(self._row)  # 行数据副本

        self._registry.upsert_recording(row)
        self._bus.publish(
            "recording.updated",
            self.public_dict(include_files=False),
            scope=self._event_scope(),
            source="VideoRecorder",
        )
        self._bus.publish(
            "log.event",
            {
                "source": "VideoRecorder",
                "message": (
                    f"录制 {self.recording_id} 结束: {state}, {len(registered_files)} 个文件, "
                    f"{self._duration:.1f}s, 缺段 {gap_count}"
                ),
                "ts": now_iso(),
            },
            scope=PUBLIC,
            source="VideoRecorder",
        )
        try:
            self._on_finished(self.recording_id, self._source.id)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 对外视图
    # ------------------------------------------------------------------
    def public_dict(self, *, include_files: bool = True) -> dict[str, Any]:
        """返回对外录制视图；include_files 时附带文件列表与播放地址。"""
        with self._lock:
            row = dict(self._row)  # 行数据副本
        row["size_kb"] = round(row.get("total_bytes", 0) / 1024.0, 1)  # 文件大小（KB）
        row["active"] = self.active  # 是否仍在录制
        if include_files:
            files = self._storage.list_files(  # 录制文件列表
                recording_id=self.recording_id,
                limit=500,
            )
            for item in files:  # 逐个补充播放地址
                item["playback_url"] = f"/api/media/{item['file_id']}/content"  # 播放地址
                item["download_url"] = f"/api/media/{item['file_id']}/content?download=1"  # 下载地址
            row["files"] = files  # 文件列表
            row["file_count"] = len(files)  # 文件数量
        return row

    def snapshot_state(self) -> dict[str, Any]:
        """返回轻量状态快照，用于轮询与诊断。"""
        with self._lock:
            return {
                "recording_id": self.recording_id,
                "source_id": self._source.id,
                "state": self._state,
                "mode": self._mode,
                "segment_seconds": self._segment_seconds,
                "duration_s": round(self._duration, 2),
                "total_bytes": self._total_bytes,
                "segments": self._segments_registered,
                "gap_count": self._gap_count,
                "error": self._error,
            }


class RecordingManager:
    """录制管理器：校验参数、维护活跃会话与源索引，并提供查询/停止/恢复能力。"""
    def __init__(
        self,
        cfg: AppConfig,
        pool,
        storage: StorageManager,
        bus: EventBus,
        registry: Registry,
        source_registry=None,
    ) -> None:
        """注入依赖并初始化活跃会话表、按源索引与恢复摘要。"""
        self._cfg = cfg  # 全局应用配置
        self._pool = pool  # 采集会话池
        self._storage = storage  # 存储管理器
        self._bus = bus  # 事件总线
        self._registry = registry  # 录制记录数据库
        self._source_registry = source_registry  # 数据源注册表
        self._active: dict[str, RecordingSession] = {}  # 活跃会话表
        self._by_source: dict[str, str] = {}  # 源 ID 到录制 ID 的索引
        self._lock = threading.RLock()  # 会话表锁
        self._recovery_summary: dict[str, Any] = {  # 启动恢复摘要
            "scanned": 0,
            "registered": 0,
            "recordings": [],
        }

    # ------------------------------------------------------------------
    def validate(
        self,
        source_id: str,
        alias: str,
        segment_seconds: int | None,
    ) -> int:
        """校验别名/ffmpeg，并按上下限规范化分段时长。"""
        self._storage.alias(alias)  # 校验别名存在
        if resolve_executable(self._cfg.recorder.ffmpeg_path) is None:
            raise dependency_missing(
                "未找到 ffmpeg，无法进行服务端录制",
                {"hint": "安装 ffmpeg 并加入 PATH，或在 config/app_config.json 中配置绝对路径"},
            )
        if segment_seconds is None:
            segment_seconds = self._cfg.recorder.segment_seconds  # 使用配置默认值
        if segment_seconds <= 0:
            return 0
        return max(
            self._cfg.recorder.min_segment_seconds,
            min(segment_seconds, self._cfg.recorder.max_segment_seconds),
        )

    def start(
        self,
        *,
        source: SourceConfig,
        alias: str,
        segment_seconds: int | None,
    ) -> dict[str, Any]:
        """启动录制：确保同源无活动录制，创建会话并登记后异步开始。"""
        segment = self.validate(source.id, alias, segment_seconds)  # 规范化分段时长
        self._storage.ensure_capacity(0)  # 启动前先拒绝配额/磁盘不足
        with self._lock:
            existing_id = self._by_source.get(source.id)  # 该源已有录制 ID
            existing = self._active.get(existing_id) if existing_id else None  # 已有会话
            if existing is not None and existing.active:
                raise AppError(
                    409,
                    ErrorCode.RECORDING_ALREADY_ACTIVE,
                    f"数据源 {source.id} 已有录制进行中",
                    {"recording_id": existing.recording_id},
                )
            session = RecordingSession(  # 新建录制会话
                cfg=self._cfg,
                pool=self._pool,
                storage=self._storage,
                bus=self._bus,
                registry=self._registry,
                source=source,
                alias=alias,
                segment_seconds=segment,
                on_finished=self._on_finished,
                source_url=self._source_registry.effective_url(source) if self._source_registry else source.url,
            )
            self._active[session.recording_id] = session
            self._by_source[source.id] = session.recording_id
        session.start()
        return session.public_dict()

    def stop(
        self,
        recording_id: str,
        *,
        reason: str = "user",
    ) -> dict[str, Any]:
        """停止录制；已结束会话返回 409。"""
        with self._lock:
            session = self._active.get(recording_id)  # 活跃会话
        if session is not None:
            if not session.active:
                return session.public_dict()
            session.request_stop(reason)
            session.wait()
            return session.public_dict()
        record = self._registry.get_recording(recording_id)  # 数据库中的录制记录
        if record is None:
            raise not_found("录制会话不存在", ErrorCode.RECORDING_NOT_FOUND)
        raise AppError(
            409,
            ErrorCode.RECORDING_NOT_ACTIVE,
            "录制会话已结束",
            {"recording_id": recording_id, "state": record["state"]},
        )

    def active_for_source(self, source_id: str) -> dict[str, Any] | None:
        """返回指定源当前活动录制状态。"""
        with self._lock:
            recording_id = self._by_source.get(source_id)  # 该源的录制 ID
            session = self._active.get(recording_id) if recording_id else None  # 对应会话
        return session.snapshot_state() if session is not None and session.active else None

    def active_states(self) -> list[dict[str, Any]]:
        """返回全部活动录制的轻量状态。"""
        with self._lock:
            sessions = list(self._active.values())  # 会话快照
        return [session.snapshot_state() for session in sessions if session.active]

    def stop_all(self, *, timeout: float = 5.0) -> None:
        """停止全部活动录制，并在超时预算内等待收尾。"""
        with self._lock:
            sessions = list(self._active.values())  # 会话快照
        for session in sessions:  # 逐个请求停止
            if session.active:
                session.request_stop("shutdown")
        deadline = time.time() + timeout  # 等待截止时刻
        for session in sessions:  # 等待会话收尾
            session.wait(timeout=max(1.0, deadline - time.time()))

    # ------------------------------------------------------------------
    # 启动恢复
    # ------------------------------------------------------------------
    @property
    def recovery_summary(self) -> dict[str, Any]:
        """返回上次启动恢复的摘要副本。"""
        return dict(self._recovery_summary)

    def recover_orphans(self) -> dict[str, Any]:
        """扫描上次异常退出遗留的录制文件，登记并标记为 INCOMPLETE。

        只在服务启动阶段调用（此时没有活动录制）。正常停止的录制文件已经登记，
        会按文件名去重，不会重复插入。
        """

        ffprobe = resolve_executable(self._cfg.recorder.ffprobe_path)  # ffprobe 路径
        scan_dirs: list[tuple[str, Path]] = []  # 待扫描目录
        seen_dirs: set[Path] = set()  # 已扫描目录去重
        for alias in self._cfg.storage.aliases.values():  # 遍历存储别名
            try:
                resolved = alias.path.resolve()  # 解析后的真实路径
            except OSError:
                continue
            if resolved not in seen_dirs and resolved.is_dir():
                seen_dirs.add(resolved)
                scan_dirs.append((alias.name, resolved))

        summary: dict[str, Any] = {"scanned": 0, "registered": 0, "recordings": []}  # 恢复摘要
        touched: dict[str, str] = {}  # 需要重算的录制

        # 上次运行中断的录制会话即使没有文件，也要从 RUNNING 收敛到终态。
        for record in self._registry.list_recordings(limit=500):  # 数据库录制记录
            if record["state"] not in RecordingSession.TERMINAL_STATES:
                # 记录中断录制及其开始时间
                touched[record["recording_id"]] = record.get("started_at") or now_iso()

        # 只扫描别名目录，避免误登记用户其他位置的文件
        for alias_name, directory in scan_dirs:  # 别名与目录
            for path in sorted(directory.glob("rec_*")):  # 候选录制文件
                if not path.is_file():
                    continue
                match = _RECORDING_FILE_RE.match(path.name)  # 文件名匹配结果
                if match is None:
                    continue
                summary["scanned"] += 1  # 扫描计数
                recording_id = match.group(1)  # 录制 ID
                segment_index = int(match.group(2)) if match.group(2) else None  # 分段号
                try:
                    if path.stat().st_size <= 0:
                        continue
                except OSError:
                    continue
                existing = self._storage.list_files(  # 已登记文件
                    recording_id=recording_id, limit=1000
                )
                if any(item.get("filename") == path.name for item in existing):
                    continue
                duration = ffprobe_duration(ffprobe, path) or 0.0  # 媒体时长
                record_row = self._registry.get_recording(recording_id)  # 录制记录
                try:
                    self._storage.adopt_file(
                        alias_name,
                        path,
                        kind="VIDEO",
                        format=path.suffix.lstrip(".").lower(),
                        source_id=(record_row or {}).get("source_id") or "recovered",
                        recording_id=recording_id,
                        segment_index=segment_index,
                        duration_s=round(duration, 3),
                        metadata={
                            "recovered": True,
                            "continuous": segment_index is None,
                            "container": path.suffix.lstrip(".").lower(),
                        },
                    )
                except (AppError, OSError) as exc:  # 登记异常
                    summary["recordings"].append(  # 记录失败详情
                        {
                            "recording_id": recording_id,
                            "state": "RECOVERY_FAILED",
                            "error": str(exc),
                        }
                    )
                    continue
                summary["registered"] += 1  # 登记计数
                if recording_id not in touched:
                    try:
                        started = (  # 推断的录制开始时间
                            datetime.fromtimestamp(path.stat().st_mtime)
                            .astimezone()
                            .isoformat(timespec="seconds")
                        )
                    except (OSError, ValueError):
                        started = now_iso()  # 回退当前时间
                    touched[recording_id] = started  # 记录开始时间

        for recording_id, started_hint in touched.items():  # 录制 ID 与开始时间提示
            row = self._refresh_recovered_recording(recording_id, started_hint)  # 刷新后的记录
            if row is not None:
                summary["recordings"].append(  # 记录恢复结果
                    {
                        "recording_id": recording_id,
                        "state": row.get("state"),
                        "segments": row.get("segments", 0),
                        "duration_s": row.get("duration_s", 0.0),
                        "error": row.get("error"),
                    }
                )

        self._recovery_summary = summary  # 保存恢复摘要
        return summary

    def _refresh_recovered_recording(
        self, recording_id: str, started_hint: str
    ) -> dict[str, Any] | None:
        """根据已登记文件重算恢复会话的分段、时长与缺段并落库。"""
        files = self._storage.list_files(  # 已登记录制文件
            recording_id=recording_id, limit=1000
        )
        record = self._registry.get_recording(recording_id)  # 数据库录制记录
        now = now_iso()  # 当前时间
        if not files:
            if record is not None and record["state"] not in RecordingSession.TERMINAL_STATES:
                record.update(
                    {
                        "state": "FAILED",
                        "stopped_at": now,
                        "segments": 0,
                        "duration_s": 0.0,
                        "total_bytes": 0,
                        "gap_count": 0,
                        "error": record.get("error") or "服务重启，录制未产生可登记文件",
                    }
                )
                self._registry.upsert_recording(record)
                return record
            return None

        # 恢复会话以已登记分片为准重算统计，缺失的序号计入缺段
        total_bytes = sum(int(item.get("size_bytes") or 0) for item in files)  # 总字节数
        total_duration = sum(float(item.get("duration_s") or 0) for item in files)  # 总时长
        indices = [  # 已有分段号
            int(item["segment_index"])
            for item in files  # 遍历文件
            if item.get("segment_index") is not None
        ]
        gap_count = 0  # 缺失分段数
        if indices:
            gap_count = len(set(range(1, max(indices) + 1)) - set(indices))  # 缺失分段数
        files.sort(key=lambda item: (item.get("segment_index") or 0, item.get("created_at") or ""))

        if record is None:
            row: dict[str, Any] = {  # 新建恢复记录
                "recording_id": recording_id,
                "source_id": files[0].get("source_id") or "recovered",
                "alias": files[0].get("alias") or self._cfg.storage.default_alias,
                "state": "INCOMPLETE",
                "mode": "recovered",
                "segment_seconds": 0 if not indices else None,
                "started_at": started_hint,
                "stopped_at": now,
                "segments": len(files),
                "duration_s": round(total_duration, 3),
                "total_bytes": total_bytes,
                "gap_count": gap_count,
                "error": "服务重启后发现未登记的录制文件，已自动恢复",
                "metadata": {
                    "recovered": True,
                    "recovered_files": len(files),
                },
            }
        else:
            row = dict(record)  # 现有记录副本
            state = row.get("state")  # 原状态
            error = row.get("error")  # 原错误信息
            if state not in RecordingSession.TERMINAL_STATES:
                state = "INCOMPLETE"  # 标记恢复为不完整
                error = error or "服务重启，录制已中断；文件已自动恢复"  # 中断原因
            elif gap_count > 0:
                state = "INCOMPLETE"  # 存在缺段
                error = error or f"恢复时发现缺失分片，缺段 {gap_count}"  # 缺段原因
            row.update(
                {
                    "state": state,
                    "stopped_at": row.get("stopped_at") or now,
                    "segments": len(files),
                    "duration_s": round(total_duration, 3),
                    "total_bytes": total_bytes,
                    "gap_count": gap_count,
                    "error": error,
                    "metadata": {
                        **(row.get("metadata") or {}),
                        "recovered": True,
                        "recovered_files": len(files),
                    },
                }
            )
        self._registry.upsert_recording(row)
        return row

    def _on_finished(self, recording_id: str, source_id: str) -> None:
        """录制结束回调：从活跃表与源索引中移除会话。"""
        with self._lock:
            self._active.pop(recording_id, None)
            if self._by_source.get(source_id) == recording_id:
                self._by_source.pop(source_id, None)


def _parse_hhmmss(value: str) -> float | None:
    """把 HH:MM:SS(.ms) 文本解析为秒；格式非法返回 None。"""
    try:
        parts = value.split(":")  # 拆分时分秒
        if len(parts) != 3:
            return None
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    except (ValueError, TypeError):
        return None
