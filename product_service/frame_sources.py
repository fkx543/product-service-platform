"""数据源适配与帧抓取。

对上层统一暴露 ``FrameGrabber`` 接口，屏蔽“本机摄像头 / RTSP”实现差异。
RtspClientPool 只依赖该接口，因此新增数据源（例如 USB 采集卡）只需实现一个 Grabber。
"""

from __future__ import annotations

import json
import os
import platform
import socket
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from .config import AppConfig, SourceConfig
from .errors import AppError, ErrorCode, dependency_missing, not_found

try:  # 可选依赖：缺失时服务仍可启动，但无法取帧
    import cv2  # type: ignore
    HAS_CV2 = True  # OpenCV 是否可用
except Exception:  # pragma: no cover - 依赖缺失环境
    cv2 = None  # type: ignore
    HAS_CV2 = False  # OpenCV 不可用


@dataclass
class FramePacket:
    """一帧解码结果：序号、时间戳、BGR 图像与尺寸。"""
    index: int  # 帧序号，从 1 递增
    ts: float  # 采集时间戳（秒）
    image: Any  # numpy.ndarray, BGR
    width: int  # 图像宽度（像素）
    height: int  # 图像高度（像素）
    codec: str = "BGR24"  # 像素格式标识

    def summary(self) -> dict[str, Any]:
        """返回帧的轻量元信息，不包含像素数据。"""
        return {
            "frame_no": self.index,
            "timestamp": round(self.ts, 3),#四舍五入保留到小数点后 3 位
            "width": self.width,
            "height": self.height,
            "codec": self.codec,
        }


def _diagnose_rtsp(url: str) -> str:
    """在 OpenCV 拉流失败后做一次轻量 TCP 诊断，给用户可操作的原因。"""

    try:
        #解析 URL，提取主机名和端口
        parsed = urlparse(url)
    except ValueError:
        return "RTSP 地址格式无效"
    host = parsed.hostname  # URL 中的主机名
    port = parsed.port or 554  # 端口，缺省 554
    if not host:
        return "RTSP 地址缺少主机名"
    try:
        with socket.create_connection((host, port), timeout=1.5):
            pass
    except ConnectionRefusedError:
        return f"RTSP 服务未启动或端口未监听 ({host}:{port})"
    except socket.timeout:
        return f"RTSP 连接超时 ({host}:{port})"
    except socket.gaierror:
        return f"无法解析 RTSP 主机 ({host})"
    except OSError as exc:  # 其他网络异常
        return f"RTSP 网络错误 ({host}:{port}): {exc}"
    return f"端口 {host}:{port} 可连接，但拉流失败（请检查路径、鉴权或编码）"

#fra
class FrameGrabber(ABC):
    """抓帧器抽象基类：统一 open/read/close 与模式描述。"""
    def __init__(self, spec: SourceConfig, cfg: AppConfig, url_override: str | None = None) -> None:
        """保存数据源配置、全局配置与最终生效的拉流地址。"""
        #spec: SourceConfig：当前单个数据源的专属配置（例如某一路摄像头、某个视频通道的配置，里面包含它自己的 url、帧率、通道号等
        #cfg: AppConfig：全局应用配置，包含所有数据源的配置、RTSP 默认参数等
        self.spec = spec
        self.cfg = cfg
        #第 1 优先级（最高）：url_override —— 如果调用方显式传入了临时地址（非 None 且非空字符串 ""），直接采用它。
        #第 2 优先级（中等）：spec.url —— 如果没有临时覆盖，就使用当前这路数据源自己配置的地址。
        #第 3 优先级（兜底）：cfg.rtsp.default_rtsp_url —— 如果这路数据源也没单独配地址，就回退到全局配置里的默认 RTSP 拉流地址。
        self.url = (url_override or spec.url or cfg.rtsp.default_rtsp_url).strip()

    @abstractmethod
    def open(self) -> None:
        """打开底层设备或流；失败应抛 AppError。"""
        ...

    @abstractmethod
    def read(self) -> FramePacket | None:
        """读取一帧；无帧返回 None，由调用方决定重连。"""
        ...

    @abstractmethod
    def close(self) -> None:
        """释放底层资源，必须可重复调用。"""
        ...

    @property
    @abstractmethod
    def mode(self) -> str:
        """返回人类可读的采集模式描述。"""
        ...


class OpenCvGrabber(FrameGrabber):
    """摄像头 / RTSP 抓帧器（OpenCV + FFmpeg 后端）。"""

    def __init__(self, spec: SourceConfig, cfg: AppConfig, url_override: str | None = None) -> None:
        """初始化 OpenCV 抓帧器状态与帧序号。"""
        super().__init__(spec, cfg, url_override)
        self._cap = None  # OpenCV 视频捕获对象
        self._index = 0  # 已读取帧计数
        #mode 用于描述当前抓帧器的工作模式（例如摄像头编号或 RTSP 地址），方便日志和调试输出。
        self._mode = spec.kind.upper()

    def open(self) -> None:
        """按平台选择摄像头后端或设置 FFmpeg 低延迟参数后打开流；失败时释放资源并抛错。"""
        if not HAS_CV2:
            raise dependency_missing(
                "未安装 opencv-python，无法解码视频帧",
                {"hint": "pip install opencv-python"},
            )
        assert cv2 is not None
        if self.spec.kind == "camera":
            # 选择摄像头后端：Windows 优先 DirectShow，Linux 优先 V4L2，其他平台或 auto 回退 CAP_ANY。
            backend = cv2.CAP_ANY
            # 选择摄像头后端的优先级：
            # 1. cfg.rtsp.camera_backend 配置项（如果配置了 dshow 或 v4l2，则强制使用该后端）
            # 2. auto（默认值）：Windows 平台使用 dshow，Linux 平台使用 v4l2，其他平台使用 CAP_ANY。
            #读取全局配置中指定的摄像头/视频流解码后端（camera_backend）
            #"auto"：自动选择当前设备最合适的可用后端
            #"opencv" / "cv2"：使用 OpenCV 默认后端
            #"ffmpeg"：强制走 FFmpeg 软解/硬解
            #"gstreamer"：走 GStreamer 媒体管道（在树莓派、Jetson 等嵌入式设备上很常见）
        #"v4l2" / "dshow"：分别对应 Linux 或 Windows 平台的原生摄像头驱动后端
            wanted = (self.cfg.rtsp.camera_backend or "auto").lower()
            if wanted in {"dshow", "auto"} and platform.system() == "Windows":
                backend = getattr(cv2, "CAP_DSHOW", cv2.CAP_ANY)
            elif wanted in {"v4l2", "auto"} and platform.system() == "Linux":
                backend = getattr(cv2, "CAP_V4L2", cv2.CAP_ANY)
            self._cap = cv2.VideoCapture(self.spec.device_index, backend)  # 打开摄像头
            self._mode = f"摄像头 #{self.spec.device_index}"
        else:
            # 让 FFmpeg 以 TCP 拉流并设置 socket 超时，避免 read() 永久阻塞；
            # nobuffer / low_delay / max_delay=0 避免 FFmpeg 默认 0.7s 级缓冲。
            transport = (self.cfg.rtsp.transport or "udp").lower()  # 传输协议
            if transport not in {"udp", "tcp"}:
                transport = "udp"  # 非法值回退 UDP
            # 设置 FFmpeg 拉流参数，确保低延迟和快速响应
            #rtsp_transport：指定 RTSP 传输协议，udp 或 tcp
            #stimeout：设置 socket 超时时间，单位微秒，避免 read() 永久阻塞
            #fflags：设置 FFmpeg 标志，nobuffer 表示不使用缓冲，low_delay 表示低延迟模式
            #flags：设置 FFmpeg 标志，low_delay 表示低延迟模式
            #max_delay：设置最大延迟，单位微秒，0 表示不限制延迟
            #reorder_queue_size：设置重排序队列大小，0 表示不使用重排序队列
            #在调用 OpenCV 打开 RTSP 视频流之前，通过设置操作系统环境变量，把自定义的底层 FFmpeg 网络传输与解码参数（指定传输协议、5 秒断线超时、禁用缓冲低延迟）传递给 OpenCV
            os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = (
                f"rtsp_transport;{transport}|stimeout;5000000|"
                "fflags;nobuffer|flags;low_delay|max_delay;0|reorder_queue_size;0"
            )
            # 使用 OpenCV 打开 RTSP 流
            self._cap = cv2.VideoCapture(self.url)  # 打开 RTSP 流
            #把当前抓帧器的工作模式描述为 RTSP 地址，方便日志和调试输出。
            self._mode = f"RTSP ({self.url})"

        if self._cap is None or not self._cap.isOpened():
            self.close()
            if self.spec.kind == "rtsp":
                detail = _diagnose_rtsp(self.url)  # 诊断失败原因
                message = f"无法连接 RTSP 数据源: {detail}"  # 对外错误信息
            else:
                detail = "摄像头可能被其他程序占用、未授权或设备不存在"  # 诊断提示
                message = f"无法打开摄像头 #{self.spec.device_index}: {detail}"  # 对外错误信息
            raise AppError(
                503,
                ErrorCode.SOURCE_UNAVAILABLE,
                message,
                {
                    "source_id": self.spec.id,
                    "url": self.url if self.spec.kind == "rtsp" else None,
                    "hint": detail,
                },
            )

        if self.spec.width:
            self._cap.set(cv2.CAP_PROP_FRAME_WIDTH, float(self.spec.width))
        if self.spec.height:
            self._cap.set(cv2.CAP_PROP_FRAME_HEIGHT, float(self.spec.height))
        if self.spec.fps:
            self._cap.set(cv2.CAP_PROP_FPS, float(self.spec.fps))
            # 尽量降低 OpenCV 内部缓冲，减少实时画面滞后（不是历史帧延迟功能）
        try:
            self._cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:
            pass

    def read(self) -> FramePacket | None:
        """读取并包装一帧；解码失败返回 None。"""
        if self._cap is None:
            return None
        #抓取一帧图像
        ok, frame = self._cap.read()
        if not ok or frame is None:
            return None
        #增加帧序号，获取图像尺寸，并返回一个 FramePacket 对象，包含帧的索引、时间戳、图像数据、宽度、高度和编解码信息。
        self._index += 1
        height, width = frame.shape[:2]  # 解构出帧高与帧宽
        return FramePacket(
            index=self._index,
            ts=time.time(),
            image=frame,
            width=int(width),
            height=int(height),
            codec="BGR24/decoded",
        )

    def close(self) -> None:
        """释放 VideoCapture；异常吞掉以保证幂等。"""
        if self._cap is not None:
            try:
                self._cap.release()
            except Exception:
                pass
            self._cap = None  # 清空捕获对象

    @property
    def mode(self) -> str:
        """返回摄像头编号或 RTSP 地址描述。"""
        return self._mode


def create_grabber(spec: SourceConfig, cfg: AppConfig, url_override: str | None = None) -> FrameGrabber:
    """按数据源类型创建摄像头/RTSP OpenCV 抓帧器。"""
    return OpenCvGrabber(spec, cfg, url_override)


class SourceRegistry:
    """数据源目录 + 可持久化的 RTSP 地址覆盖。"""

    def __init__(self, cfg: AppConfig) -> None:
        """保存配置与运行时地址覆盖表。"""
        self._cfg = cfg  # 全局应用配置
        self._overrides_path = cfg.storage_root / "rtsp_sources.json"  # 地址覆盖落盘文件
        self._lock = threading.Lock()  # 保护覆盖表与落盘操作
        self._url_overrides: dict[str, str] = {}  # 运行时地址覆盖表
        self._load_overrides()  # 恢复上次保存的 RTSP 地址

    def all(self) -> list[SourceConfig]:
        """返回配置中的全部数据源。"""
        return list(self._cfg.sources)

    def _load_overrides(self) -> None:
        """从存储根目录读取上次保存的 RTSP 地址；损坏时静默回退配置地址。"""
        try:
            raw = json.loads(self._overrides_path.read_text("utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        self._url_overrides = {
            str(key): str(value).strip()
            for key, value in raw.items()
            if str(value).strip()
        }

    def _save_overrides(self) -> None:
        """原子写入地址覆盖表，确保服务重启后仍使用页面填写的地址。"""
        payload = json.dumps(self._url_overrides, ensure_ascii=False, indent=2)
        try:
            self._overrides_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._overrides_path.with_suffix(".json.tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self._overrides_path)
        except OSError:
            # 存储只读或磁盘满时仍允许本次运行使用新地址
            pass

    def set_url(self, source_id: str, url: str) -> None:
        """记录某数据源的地址覆盖并立即落盘。"""
        with self._lock:
            self._url_overrides[source_id] = url  # 记录覆盖地址
            self._save_overrides()

    def effective_url(self, spec: SourceConfig) -> str:
        """地址优先级：运行时覆盖 > 配置地址 > 默认 RTSP。"""
        with self._lock:
            override = self._url_overrides.get(spec.id)  # 运行时覆盖地址
        if override:
            return override
        return spec.url or self._cfg.rtsp.default_rtsp_url

    def get(self, source_id: str) -> SourceConfig:
        """按 id 取数据源；不存在抛 404。"""
        spec = self._cfg.source(source_id)  # 按 id 查找数据源
        if spec is None:
            raise not_found(f"数据源不存在: {source_id}", ErrorCode.SOURCE_NOT_FOUND)
        return spec

    def describe(self, spec: SourceConfig) -> dict[str, Any]:
        """输出数据源描述。"""
        transport = None
        if spec.kind == "rtsp":
            transport = (self._cfg.rtsp.transport or "udp").lower()
        return {
            "source_id": spec.id,
            "label": spec.label,
            "kind": spec.kind,
            "resolution": f"{spec.width}x{spec.height}",
            "fps": spec.fps,
            "url": self.effective_url(spec) if spec.kind == "rtsp" else None,
            "transport": transport,
            "exclusive_group": spec.exclusive_group,
        }

    def list_descriptions(self) -> list[dict[str, Any]]:
        """返回全部数据源描述。"""
        return [self.describe(spec) for spec in self._cfg.sources]
