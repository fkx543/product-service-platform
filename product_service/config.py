"""配置加载。

配置优先级（后者覆盖前者）：
    内置默认值  <  config/app_config.json  <  环境变量

设计原则：
- 配置文件面向运维，字段稳定；
- RTSP 地址运行时覆盖保存在 storage/rtsp_sources.json，由 SourceRegistry 读取；
- 所有相对路径统一相对项目根目录解析，避免受启动 CWD 影响。

阅读提示：
- 本文件先定义 dataclass 默认值，再定义 JSON 默认字典，最后由 load_config 合并；
- 任何数值都会经过 _as_int/_as_float/_as_bool 夹取，非法值回落默认值。
"""

from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# 项目根目录，所有相对路径的解析基准
PROJECT_ROOT = Path(__file__).resolve().parent.parent
# 默认主配置路径：config/app_config.json
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "app_config.json"
# 默认媒体/数据库/日志根目录
DEFAULT_STORAGE_ROOT = PROJECT_ROOT / "storage"


@dataclass
class ServerConfig:
    """HTTP 服务参数：监听地址/端口、候选端口与请求体上限。"""
    # 监听地址；0.0.0.0 表示所有网卡，127.0.0.1 仅本机
    host: str = "127.0.0.1"
    # 首选监听端口
    port: int = 18080
    # 端口被占用时依次尝试的备用端口
    candidate_ports: tuple[int, ...] = (18080, 18088, 28080, 38080, 8899, 9090)
    # 启动后是否自动打开浏览器
    open_browser: bool = True
    # 单个请求体最大字节数（默认 12MB）
    max_request_bytes: int = 12 * 1024 * 1024


@dataclass
class AliasConfig:
    """媒体目录别名：物理路径与保留天数。"""
    # 别名，当前只保留 default_media
    name: str
    # 实际落盘目录
    path: Path
    # 文件保留天数，超期由维护任务清理
    retention_days: int = 30


@dataclass
class StorageConfig:
    """存储配置：根目录、配额、磁盘安全阈值与别名表。"""
    # 存储根目录（媒体、SQLite、日志都在其下）
    root: Path = DEFAULT_STORAGE_ROOT
    # 媒体配额（GB）
    quota_gb: float = 8.0
    # 磁盘最少保留空间（GB）
    min_free_gb: float = 2.0
    # 使用率达到该百分比时推送存储告警
    warn_percent: float = 85.0
    # 别名表：名称 -> 目录/保留天数
    aliases: dict[str, AliasConfig] = field(default_factory=dict)
    # 默认别名
    default_alias: str = "default_media"


@dataclass
class RtspConfig:
    """采集与预览参数：池上限、超时/重连退避、JPEG 质量及 WebRTC 编码/码率/会话上限。"""
    # 同时存在的采集会话上限
    max_sessions: int = 4
    # 建立 RTSP 连接超时（秒）
    connect_timeout_s: float = 8.0
    # 单次读帧超时（秒）
    read_timeout_s: float = 8.0
    # 断流重连初始退避（秒）
    reconnect_initial_s: float = 1.0
    # 断流重连最大退避（秒）
    reconnect_max_s: float = 15.0
    # WebRTC/预览目标帧率
    preview_fps: float = 30.0
    # JPEG 编码质量（30–95）
    jpeg_quality: int = 90
    # 等待快照帧超时（秒）
    snapshot_timeout_s: float = 3.0
    # 未配置源 URL 时的默认 RTSP 地址
    default_rtsp_url: str = "rtsp://127.0.0.1:8554/cam"
    # RTSP 传输：udp/tcp
    transport: str = "udp"
    # 摄像头后端：auto/dshow/v4l2
    camera_backend: str = "auto"
    # WebRTC 编码：h264/vp8/auto
    webrtc_codec: str = "h264"
    # WebRTC 目标码率（kbps）
    webrtc_bitrate_kbps: int = 6000
    # WebRTC 同时会话上限
    webrtc_max_sessions: int = 4
    # WebRTC 无帧回收超时（秒）
    webrtc_idle_timeout_s: float = 30.0


@dataclass
class RecorderConfig:
    """录制参数：ffmpeg/ffprobe 路径、分段策略、容器、码率、预设与停止超时。"""
    # ffmpeg 可执行文件（PATH 或绝对路径）
    ffmpeg_path: str = "ffmpeg"
    # ffprobe 可执行文件（用于实际媒体时长）
    ffprobe_path: str = "ffprobe"
    # 0 = 不分段：持续写入单个文件，直到手动停止；>0 时按该时长切分
    segment_seconds: int = 0
    # 分段上限（秒）
    max_segment_seconds: int = 600
    # 录制容器：mp4/mkv/webm
    container: str = "mp4"
    # 转码录制码率
    video_bitrate: str = "4M"
    # libx264 预设
    preset: str = "veryfast"
    # 停止录制等待 ffmpeg 收尾的超时（秒）
    stop_timeout_s: float = 8.0
    # 显式分段时的最小时长（秒）
    min_segment_seconds: int = 2


@dataclass
class NetworkConfig:
    """动态局域网：主机名、UDP 发现与 WebRTC 网卡选择。"""

    # 空 = 使用系统 hostname；建议 psp-<序列号>
    hostname: str = ""
    # 是否启用 UDP 37020 设备发现广播
    discovery: bool = True
    # 观看端 find_device/local_receiver 使用
    discovery_port: int = 37020
    # 有线网卡名（eth0/enp3s0）；空 = 不过滤候选地址
    webrtc_interface: str = ""


@dataclass
class SourceConfig:
    """单个数据源描述：类型（camera/rtsp）、地址、分辨率、帧率与独占组。"""
    # 源 ID，例如 camera:0 / rtsp:cam
    id: str
    # 界面显示名称
    label: str
    # camera | rtsp
    kind: str
    # RTSP 地址（camera 为空）
    url: str = ""
    # 本机摄像头索引
    device_index: int = 0
    # 期望分辨率
    width: int = 640
    height: int = 480
    # 期望帧率
    fps: int = 30
    # 互斥组：同一物理设备的源不能同时打开
    exclusive_group: str = ""


@dataclass
class DeviceConfig:
    """设备身份信息。"""
    # 设备显示名
    name: str = "设备端产品服务"
    # 型号
    model: str = "PSP-1"
    # 时区
    timezone: str = "Asia/Shanghai"
    # 默认数据源 ID
    default_source: str = ""


@dataclass
class LoggingConfig:
    """日志级别、滚动文件大小与份数。"""
    # 日志级别
    level: str = "INFO"
    # 单个日志文件最大字节数
    max_bytes: int = 5 * 1024 * 1024
    # 滚动文件保留份数
    backup_count: int = 5


@dataclass
class AppConfig:
    """聚合全部配置段并提供派生路径；相对路径均已按项目根目录解析。"""
    # HTTP 服务
    server: ServerConfig = field(default_factory=ServerConfig)
    # 存储
    storage: StorageConfig = field(default_factory=StorageConfig)
    # 采集/WebRTC
    rtsp: RtspConfig = field(default_factory=RtspConfig)
    # 录制
    recorder: RecorderConfig = field(default_factory=RecorderConfig)
    # 动态网络
    network: NetworkConfig = field(default_factory=NetworkConfig)
    # 设备信息
    device: DeviceConfig = field(default_factory=DeviceConfig)
    # 日志
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    # 数据源列表
    sources: list[SourceConfig] = field(default_factory=list)
    # 项目根目录（用于解析相对路径）
    project_root: Path = PROJECT_ROOT
    # 本次加载的配置文件路径
    config_path: Path = DEFAULT_CONFIG_PATH

    # ---- 派生路径 -------------------------------------------------------
    @property
    def storage_root(self) -> Path:
        """媒体存储根目录。"""
        # 所有媒体/数据库/日志路径的公共根
        return self.storage.root

    @property
    def db_path(self) -> Path:
        """SQLite 数据库文件路径。"""
        # 固定放在存储根目录下
        return self.storage_root / "service.db"

    @property
    def log_dir(self) -> Path:
        """滚动日志目录。"""
        # 与媒体文件同根，便于整体备份/迁移
        return self.storage_root / "logs"

    def source(self, source_id: str) -> SourceConfig | None:
        """按 id 查找数据源配置；不存在返回 None。"""
        # 线性查找即可，数据源数量很少
        for item in self.sources:
            if item.id == source_id:
                return item
        # 未找到
        return None


# ---------------------------------------------------------------------------
# 默认配置
# ---------------------------------------------------------------------------

# 内置默认数据源：只保留 RTSP 拉流
_DEFAULT_SOURCES: list[dict[str, Any]] = [
    {
        "id": "rtsp:cam",
        "label": "RTSP 拉流",
        "kind": "rtsp",
        "url": "rtsp://127.0.0.1:8554/cam",
        "width": 1280,
        "height": 720,
        "fps": 25,
        "exclusive_group": "local_camera",
    },
]


def _default_config_dict() -> dict[str, Any]:
    """返回内置默认配置字典，作为配置合并的基底。"""
    # 与 dataclass 默认值保持一致；JSON 文件只覆盖需要改动的字段
    return {
        # HTTP 服务
        "server": {
            "host": "127.0.0.1",
            "port": 18080,
            "candidate_ports": [18080, 18088, 28080, 38080, 8899, 9090],
            "open_browser": True,
            "max_request_bytes": 12 * 1024 * 1024,
        },
        # 存储配额和别名
        "storage": {
            "root": "storage",
            "quota_gb": 8.0,
            "min_free_gb": 2.0,
            "warn_percent": 85.0,
            "default_alias": "default_media",
            # 截屏和录屏固定保存到 storage/media
            "aliases": {
                "default_media": {
                    "path": "storage/media",
                    "retention_days": 30,
                },
            },
        },
        # RTSP 采集/预览/WebRTC 参数
        "rtsp": {
            "max_sessions": 4,
            "connect_timeout_s": 8.0,
            "read_timeout_s": 8.0,
            "reconnect_initial_s": 1.0,
            "reconnect_max_s": 15.0,
            "preview_fps": 30.0,
            "jpeg_quality": 90,
            "snapshot_timeout_s": 3.0,
            "default_rtsp_url": "rtsp://127.0.0.1:8554/cam",
            "transport": "udp",
            "camera_backend": "auto",
            "webrtc_codec": "h264",
            "webrtc_bitrate_kbps": 6000,
            "webrtc_max_sessions": 4,
            "webrtc_idle_timeout_s": 30.0,
        },
        # 录制：0 表示连续单文件
        "recorder": {
            "ffmpeg_path": "ffmpeg",
            "ffprobe_path": "ffprobe",
            "segment_seconds": 0,
            "max_segment_seconds": 600,
            "container": "mp4",
            "video_bitrate": "4M",
            "preset": "veryfast",
            "stop_timeout_s": 8.0,
            "min_segment_seconds": 2,
        },
        # 动态网络：主机名、UDP 发现、WebRTC 网卡
        "network": {
            "hostname": "",
            "discovery": True,
            "discovery_port": 37020,
            "webrtc_interface": "",
        },
        # 设备展示信息与默认源
        "device": {
            "name": "设备端产品服务",
            "model": "PSP-1",
            "timezone": "Asia/Shanghai",
            "default_source": "",
        },
        # 日志滚动
        "logging": {
            "level": "INFO",
            "max_bytes": 5 * 1024 * 1024,
            "backup_count": 5,
        },
        # 数据源列表；默认见 _DEFAULT_SOURCES
        "sources": _DEFAULT_SOURCES,
    }


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """递归合并字典，overlay 覆盖 base；返回深拷贝，避免修改默认值。"""
    # 先深拷贝，防止后续修改污染内置默认配置
    result = copy.deepcopy(base)
    # 逐项覆盖
    for key, value in overlay.items():
        # 两边都是 dict 时递归合并；否则直接替换
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    # 返回合并结果
    return result


def _resolve_path(root: Path, value: str | Path) -> Path:
    """相对路径按项目根解析为绝对路径，绝对路径原样返回。"""
    # 统一转 Path，兼容字符串配置
    path = Path(value)
    # 相对路径以项目根为基准，避免受启动 CWD 影响
    return path if path.is_absolute() else (root / path).resolve()


def _as_float(value: Any, default: float, minimum: float, maximum: float) -> float:
    """安全转 float 并夹到闭区间；非法值返回默认值。"""
    try:
        # 允许字符串/整数/浮点
        parsed = float(value)  # 解析后的数值
    except (TypeError, ValueError):
        # 非法值回落默认
        return default
    # 夹取范围，防止异常配置导致运行期崩溃
    return max(minimum, min(maximum, parsed))


def _as_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    """安全转 int 并夹到闭区间；非法值返回默认值。"""
    try:
        # 允许字符串/整数/浮点（浮点会截断）
        parsed = int(value)  # 解析后的数值
    except (TypeError, ValueError):
        # 非法值回落默认
        return default
    # 夹取范围
    return max(minimum, min(maximum, parsed))


def _as_bool(value: Any, default: bool) -> bool:
    """宽松布尔解析：支持 bool 与 1/true/yes/on 字符串，其余回落默认值。"""
    # 已经是 bool 直接返回
    if isinstance(value, bool):
        return value
    # 字符串按常见真值解析
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    # 其他类型回落默认
    return default


def _read_json(path: Path) -> dict[str, Any]:
    """读取 JSON 字典；文件缺失或内容非法时返回空字典而不抛异常。"""
    try:
        # 统一 UTF-8，允许中文路径/注释字段
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        # 只接受对象；数组/标量视为无效配置
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        # 首次启动没有配置文件是正常情况
        return {}
    except (OSError, json.JSONDecodeError):
        # 文件损坏/权限不足时回落到默认配置
        return {}


def load_config(
    config_path: Path | str | None = None,
    *,
    env: dict[str, str] | None = None,
) -> AppConfig:
    """读取并规范化配置。任何非法值都会回落到安全默认值。"""

    # 允许测试注入环境变量；生产环境读取进程环境
    env = env if env is not None else dict(os.environ)
    # 未指定路径时使用默认 app_config.json
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    # 先取内置默认，再用 JSON 覆盖；不存在的字段保留默认
    raw = _deep_merge(_default_config_dict(), _read_json(path))
    # 相对路径统一相对项目根解析
    root = PROJECT_ROOT

    # 按段取出原始配置，后续逐字段校验/夹取
    server_raw = raw["server"]  # HTTP 服务段
    storage_raw = raw["storage"]  # 存储段
    rtsp_raw = raw["rtsp"]  # 采集/WebRTC 段
    recorder_raw = raw["recorder"]  # 录制段
    network_raw = raw["network"]  # 网络段
    device_raw = raw["device"]  # 设备信息段
    logging_raw = raw["logging"]  # 日志段

    # 环境变量优先于 JSON：PSP_HOST / PSP_PORT / PSP_OPEN_BROWSER
    # 监听地址
    host = env.get("PSP_HOST", server_raw.get("host", "127.0.0.1"))
    # 监听端口，夹取到 1–65535
    port = _as_int(env.get("PSP_PORT", server_raw.get("port", 18080)), 18080, 1, 65535)
    # 启动后是否自动打开浏览器
    open_browser = _as_bool(env.get("PSP_OPEN_BROWSER", server_raw.get("open_browser", True)), True)

    # 候选端口：配置列表 + 主端口，去重、过滤 1–65535
    # 合法候选端口列表
    candidates: list[int] = []
    for item in list(server_raw.get("candidate_ports") or []) + [port]:
        try:
            # 当前候选端口
            candidate = int(item)
        except (TypeError, ValueError):
            continue
        if 1 <= candidate <= 65535 and candidate not in candidates:
            candidates.append(candidate)
    # 至少保留 18080，避免空列表
    if not candidates:
        candidates = [18080]

    # 别名表：名称 -> 物理路径/保留天数
    aliases: dict[str, AliasConfig] = {}
    # name 为别名，alias_raw 为原始配置
    for name, alias_raw in (storage_raw.get("aliases") or {}).items():
        # 非对象值视为空配置，使用默认字段
        alias_raw = alias_raw if isinstance(alias_raw, dict) else {}
        # 别名的物理路径
        alias_path = alias_raw.get("path", f"storage/{name}")
        aliases[name] = AliasConfig(
            name=name,
            # 相对路径转绝对
            path=_resolve_path(root, alias_path),
            # 保留期夹在 1–3650 天
            retention_days=_as_int(alias_raw.get("retention_days", 30), 30, 1, 3650),
        )
    # 截屏和录屏固定使用 default_media；缺失时补默认目录
    if "default_media" not in aliases:
        aliases["default_media"] = AliasConfig(
            name="default_media",
            path=_resolve_path(root, "storage/media"),
        )

    # 默认别名必须存在，否则回退到第一个别名
    default_alias = storage_raw.get("default_alias", "default_media")
    if default_alias not in aliases:
        default_alias = next(iter(aliases))  # 回退到第一个别名

    # 存储根目录支持环境变量覆盖
    storage_root = _resolve_path(root, env.get("PSP_STORAGE_ROOT", storage_raw.get("root", "storage")))
    # 数据源列表：逐项校验 id/kind，非法项丢弃
    sources: list[SourceConfig] = []
    for item in raw.get("sources") or _DEFAULT_SOURCES:
        if not isinstance(item, dict) or not item.get("id") or not item.get("kind"):
            continue
        # 数据源类型，只允许 camera/rtsp
        kind = str(item["kind"]).lower()
        if kind not in {"camera", "rtsp"}:
            continue
        # 字段逐个夹取，保证运行期不会出现非法分辨率/帧率
        sources.append(
            SourceConfig(
                id=str(item["id"]),
                label=str(item.get("label", item["id"])),
                kind=kind,
                url=str(item.get("url", "")),
                device_index=_as_int(item.get("device_index", 0), 0, 0, 32),
                width=_as_int(item.get("width", 640), 640, 16, 7680),
                height=_as_int(item.get("height", 480), 480, 16, 4320),
                fps=_as_int(item.get("fps", 30), 30, 1, 120),
                exclusive_group=str(item.get("exclusive_group", "") or ""),
            )
        )

    # 组装最终 AppConfig；每个字段都经过校验/夹取
    cfg = AppConfig(
        # HTTP 服务
        server=ServerConfig(
            host=host,
            port=port,
            candidate_ports=tuple(candidates),
            open_browser=open_browser,
            max_request_bytes=_as_int(server_raw.get("max_request_bytes", 12 * 1024 * 1024), 12 * 1024 * 1024, 1024, 1024 * 1024 * 1024),
        ),
        # 存储/配额/别名
        storage=StorageConfig(
            root=storage_root,
            quota_gb=_as_float(storage_raw.get("quota_gb", 8.0), 8.0, 0.1, 5000),
            min_free_gb=_as_float(storage_raw.get("min_free_gb", 2.0), 2.0, 0.0, 1000),
            warn_percent=_as_float(storage_raw.get("warn_percent", 85.0), 85.0, 10.0, 100.0),
            aliases=aliases,
            default_alias=default_alias,
        ),
        # RTSP/预览/WebRTC
        rtsp=RtspConfig(
            max_sessions=_as_int(rtsp_raw.get("max_sessions", 4), 4, 1, 64),
            connect_timeout_s=_as_float(rtsp_raw.get("connect_timeout_s", 8.0), 8.0, 1.0, 60.0),
            read_timeout_s=_as_float(rtsp_raw.get("read_timeout_s", 8.0), 8.0, 1.0, 120.0),
            reconnect_initial_s=_as_float(rtsp_raw.get("reconnect_initial_s", 1.0), 1.0, 0.2, 30.0),
            reconnect_max_s=_as_float(rtsp_raw.get("reconnect_max_s", 15.0), 15.0, 1.0, 300.0),
            preview_fps=_as_float(rtsp_raw.get("preview_fps", 30.0), 30.0, 1.0, 60.0),
            jpeg_quality=_as_int(rtsp_raw.get("jpeg_quality", 90), 90, 30, 95),
            snapshot_timeout_s=_as_float(rtsp_raw.get("snapshot_timeout_s", 3.0), 3.0, 0.2, 30.0),
            default_rtsp_url=str(rtsp_raw.get("default_rtsp_url", "rtsp://127.0.0.1:8554/cam")),
            # 传输只允许 udp/tcp，其他值回落 udp
            transport=(
                str(rtsp_raw.get("transport", "udp")).lower()
                if str(rtsp_raw.get("transport", "udp")).lower() in {"udp", "tcp"}
                else "udp"
            ),
            camera_backend=str(rtsp_raw.get("camera_backend", "auto")),
            # 编码只允许 auto/h264/vp8，其他值回落 h264
            webrtc_codec=(
                str(rtsp_raw.get("webrtc_codec", "h264")).lower()
                if str(rtsp_raw.get("webrtc_codec", "h264")).lower() in {"auto", "h264", "vp8"}
                else "h264"
            ),
            webrtc_bitrate_kbps=_as_int(
                rtsp_raw.get("webrtc_bitrate_kbps", 6000), 6000, 500, 20000
            ),
            webrtc_max_sessions=_as_int(
                rtsp_raw.get("webrtc_max_sessions", 4), 4, 1, 16
            ),
            webrtc_idle_timeout_s=_as_float(
                rtsp_raw.get("webrtc_idle_timeout_s", 30.0), 30.0, 5.0, 600.0
            ),
        ),
        # 录制
        recorder=RecorderConfig(
            ffmpeg_path=str(recorder_raw.get("ffmpeg_path", "ffmpeg")),
            ffprobe_path=str(recorder_raw.get("ffprobe_path", "ffprobe")),
            segment_seconds=_as_int(recorder_raw.get("segment_seconds", 0), 0, 0, 600),
            max_segment_seconds=_as_int(recorder_raw.get("max_segment_seconds", 600), 600, 2, 3600),
            container=str(recorder_raw.get("container", "mp4")),
            video_bitrate=str(recorder_raw.get("video_bitrate", "4M")),
            preset=str(recorder_raw.get("preset", "veryfast")),
            stop_timeout_s=_as_float(recorder_raw.get("stop_timeout_s", 8.0), 8.0, 1.0, 60.0),
            min_segment_seconds=_as_int(recorder_raw.get("min_segment_seconds", 2), 2, 1, 60),
        ),
        # 动态网络
        network=NetworkConfig(
            hostname=str(network_raw.get("hostname", "") or ""),
            discovery=_as_bool(network_raw.get("discovery", True), True),
            discovery_port=_as_int(network_raw.get("discovery_port", 37020), 37020, 1024, 65535),
            webrtc_interface=str(network_raw.get("webrtc_interface", "") or ""),
        ),
        # 设备信息
        device=DeviceConfig(
            name=str(device_raw.get("name", "设备端产品服务")),
            model=str(device_raw.get("model", "PSP-1")),
            timezone=str(device_raw.get("timezone", "Asia/Shanghai")),
            default_source=str(device_raw.get("default_source", "") or ""),
        ),
        # 日志
        logging=LoggingConfig(
            level=str(env.get("PSP_LOG_LEVEL", logging_raw.get("level", "INFO"))),
            max_bytes=_as_int(logging_raw.get("max_bytes", 5 * 1024 * 1024), 5 * 1024 * 1024, 65536, 1024 * 1024 * 1024),
            backup_count=_as_int(logging_raw.get("backup_count", 5), 5, 1, 50),
        ),
        sources=sources,
        project_root=root,
        config_path=path,
    )

    return cfg
