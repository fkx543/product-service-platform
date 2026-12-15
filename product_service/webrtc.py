"""WebRtcPreview：把 RtspClientPool 的解码帧以 WebRTC 推给浏览器。

设计约束：
- 信令走产品服务的 REST（`POST /api/sources/{id}/webrtc/offer`），浏览器不直连裸 MediaMTX；
- 媒体帧来自 SourceSession 的最新解码结果，因此预览、快照、录制仍共享同一路采集；
- aiortc 是可选依赖：未安装时端点返回 503，前端显示错误提示；
- 每个 PeerConnection 对应一个订阅者，按 idle 超时回收，避免浏览器异常退出后泄漏。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any

import numpy as np

from .config import AppConfig
from .errors import AppError, ErrorCode, conflict, dependency_missing
from .events import DEVELOPER, EventBus
from .network import install_ice_address_filter
from .rtsp_pool import SourceSession
from .utils import new_id
from .utils import now_iso, to_iso

try:  # 可选依赖：缺失时服务仍可启动，只是没有 WebRTC
    import av
    from aiortc import (
        RTCConfiguration,
        RTCPeerConnection,
        RTCRtpSender,
        RTCSessionDescription,
        VideoStreamTrack,
    )
    from aiortc.codecs import h264 as _h264_codec
    from aiortc.codecs import vpx as _vpx_codec
    from aiortc.mediastreams import MediaStreamError

    HAS_AIORTC = True  # aiortc 是否可用
except Exception:  # pragma: no cover - 依赖缺失环境
    av = None  # PyAV 占位
    MediaStreamError = Exception  # 占位异常类型
    RTCConfiguration = None  # 占位配置类
    RTCPeerConnection = None  # 占位连接类
    RTCRtpSender = None  # 占位发送器类
    RTCSessionDescription = None  # 占位 SDP 类
    _h264_codec = None  # H.264 编码模块占位
    _vpx_codec = None  # VP8 编码模块占位

    class VideoStreamTrack:  # type: ignore[no-redef]
        """aiortc 缺失时的占位基类，保证模块可导入。"""

    HAS_AIORTC = False  # aiortc 不可用

LOGGER = logging.getLogger("product_service.webrtc")  # 模块日志器
_ICE_TIMEOUT_S = 2.0  # ICE 收集等待上限
_FRAME_TIMEOUT_S = 5.0  # 无帧超时阈值
_JANITOR_INTERVAL_S = 5.0  # 空闲会话清理间隔


def apply_video_bitrate(bitrate_bps: int) -> None:
    """抬高 aiortc 的默认编码码率。

    aiortc 内置默认值：VP8 500 kbps（上限 1.5 Mbps）、H264 1 Mbps（上限 3 Mbps）。
    对 640×480@30 的清晰度不够；这里按配置提高默认值与上限，浏览器 REMB
    仍可在运行期下调，避免拥塞。
    """

    if not HAS_AIORTC or _h264_codec is None or _vpx_codec is None:
        return
    bitrate = max(250_000, min(int(bitrate_bps), 20_000_000))  # 限幅后的码率
    _h264_codec.DEFAULT_BITRATE = bitrate  # H.264 默认码率
    _h264_codec.MAX_BITRATE = max(bitrate, _h264_codec.MAX_BITRATE)  # H.264 码率上限
    _vpx_codec.DEFAULT_BITRATE = bitrate  # VP8 默认码率
    _vpx_codec.MAX_BITRATE = max(bitrate, _vpx_codec.MAX_BITRATE)  # VP8 码率上限


class SourceVideoTrack(VideoStreamTrack):
    """从已有 SourceSession 取最新 BGR 帧，按固定节奏输出 RGB 视频帧。"""

    def __init__(self, session: SourceSession, *, fps: float) -> None:
        """保存采集会话、目标帧率与首帧时间基准。"""
        super().__init__()
        self._session = session  # 来源采集会话
        self._fps = max(1.0, min(30.0, float(fps)))  # 输出帧率
        self._started = time.monotonic()  # 时间基准
        self._count = 0  # 已输出帧数
        self._image: Any = None  # 最近一帧图像
        self._last_frame_at = time.time()  # 最近取帧时间
        self._stopped = False  # 是否已停止

    @property
    def last_frame_at(self) -> float:
        """最近一次成功取到源帧的时间戳。"""
        return self._last_frame_at

    def stop(self) -> None:  # noqa: D401 - 覆盖 MediaStreamTrack.stop
        """标记停止并调用父类停止，使 recv 抛出 MediaStreamError。"""
        self._stopped = True  # 标记已停止
        super().stop()

    async def recv(self) -> Any:
        """按固定节奏输出一帧：等待源帧、裁剪奇数尺寸、转 RGB 并设置 90kHz 时间基。"""
        if self._stopped:
            raise MediaStreamError
        target = self._started + self._count / self._fps  # 本帧目标时刻
        delay = target - time.monotonic()  # 需要等待的时长
        if delay > 0:
            await asyncio.sleep(delay)

        # 新会话首帧可能晚于 PeerConnection 建立；在超时窗口内持续等待，
        # 不要因为 self._image 还是 None 就立刻结束视频轨（否则浏览器会黑屏/回退）。
        while True:
            packet = await asyncio.to_thread(self._session.wait_for_frame, 1.0)  # 等待源帧
            if packet is not None:
                self._image = packet.image  # 更新缓存图像
                self._last_frame_at = time.time()  # 更新取帧时间
            if self._image is not None:
                break
            if time.time() - self._started > _FRAME_TIMEOUT_S:
                raise MediaStreamError

        if time.time() - self._last_frame_at > _FRAME_TIMEOUT_S:
            raise MediaStreamError

        image = self._image  # 当前图像
        height, width = image.shape[:2]  # 图像高宽
        if width % 2 or height % 2:  # VP8/H.264 要求偶数尺寸
            image = image[: height - height % 2, : width - width % 2]  # 裁剪到偶数尺寸
        rgb = np.ascontiguousarray(image[:, :, ::-1])  # BGR 转 RGB
        frame = av.VideoFrame.from_ndarray(rgb, format="rgb24")  # 视频帧对象
        frame.pts = int((target - self._started) * 90000)  # 90kHz 时间戳
        frame.time_base = Fraction(1, 90000)  # 时间基
        self._count += 1  # 累计输出帧数
        return frame


@dataclass
class PeerSession:
    """一个浏览器预览会话：PeerConnection、视频轨、属主与状态。"""
    session_id: str  # 预览会话 ID
    source_id: str  # 数据源 ID
    pc: Any  # RTCPeerConnection
    track: SourceVideoTrack  # 视频轨
    created_at: float = field(default_factory=time.time)  # 创建时间
    state: str = "new"  # 连接状态

    def summary(self) -> dict[str, Any]:
        """返回会话摘要（含空闲秒数）。"""
        return {
            "session_id": self.session_id,
            "source_id": self.source_id,
            "state": self.state,
            "created_at": to_iso(self.created_at),
            "idle_s": round(max(0.0, time.time() - self.track.last_frame_at), 1),
        }


class WebRtcPreviewManager:
    """WebRTC 预览管理器：信令协商、编码偏好、会话上限与空闲回收。"""
    def __init__(
        self,
        cfg: AppConfig,
        sources,
        pool,
        bus: EventBus | None = None,
    ) -> None:
        """保存依赖、初始化会话表与异步锁，并应用码率与 ICE 网卡限制。"""
        self._cfg = cfg  # 全局应用配置
        self._sources = sources  # 数据源注册表
        self._pool = pool  # 采集会话池
        self._bus = bus  # 事件总线
        self._sessions: dict[str, PeerSession] = {}  # 预览会话表
        self._lock = asyncio.Lock()  # 会话表异步锁
        self._janitor: asyncio.Task | None = None  # 空闲清理任务
        apply_video_bitrate(cfg.rtsp.webrtc_bitrate_kbps * 1000)
        install_ice_address_filter(cfg.network.webrtc_interface)

    # ------------------------------------------------------------------
    # 基本信息
    # ------------------------------------------------------------------
    @property
    def available(self) -> bool:
        """aiortc 是否可用。"""
        return HAS_AIORTC

    @property
    def max_sessions(self) -> int:
        """配置的 WebRTC 会话上限。"""
        return self._cfg.rtsp.webrtc_max_sessions

    def status(self) -> dict[str, Any]:
        """返回可用性、上限与当前会话摘要。"""
        return {
            "available": self.available,
            "max_sessions": self.max_sessions,
            "active": len(self._sessions),
            "sessions": [peer.summary() for peer in self._sessions.values()],
        }

    # ------------------------------------------------------------------
    # 信令
    # ------------------------------------------------------------------
    async def offer(
        self,
        *,
        source_id: str,
        sdp: str,
        sdp_type: str,
    ) -> dict[str, Any]:
        """处理 SDP offer：校验容量、建立连接与视频轨、协商并返回 answer；失败时回收会话。"""
        if not HAS_AIORTC:
            raise dependency_missing(
                "服务端未安装 aiortc，无法建立 WebRTC 预览",
                {"hint": "pip install aiortc"},
            )
        if sdp_type != "offer":
            raise AppError(422, ErrorCode.VALIDATION_ERROR, "type 必须为 offer")
        spec = self._sources.get(source_id)  # 存在性校验
        session = self._pool.ensure(source_id)  # 采集会话
        LOGGER.debug("[webrtc] start source=%s", source_id)

        # 容量判断与会话登记放在同一把异步锁内，防止并发 offer 超出上限
        async with self._lock:
            stale = self._pop_stale_locked()  # 过期会话列表
            LOGGER.debug("[webrtc] lock acquired source=%s", source_id)
            if len(self._sessions) >= self.max_sessions:
                for peer in stale:  # 关闭过期会话
                    await self._close_peer(peer)
                raise conflict(
                    f"WebRTC 预览会话已满 ({len(self._sessions)}/{self.max_sessions})，"
                    "请关闭部分预览页后重试",
                    ErrorCode.POOL_EXHAUSTED,
                )
            pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))  # 新建连接
            track = SourceVideoTrack(session, fps=self._cfg.rtsp.preview_fps)  # 视频轨
            pc.addTrack(track)
            session_id = new_id("rtc", 10)  # 会话 ID
            peer = PeerSession(  # 预览会话
                session_id=session_id,
                source_id=source_id,
                pc=pc,
                track=track,
            )
            self._sessions[session_id] = peer  # 登记预览会话
            self._ensure_janitor()

        # 其余过期会话在锁外关闭，避免 aiortc 回调重入导致死锁
        for peer in stale:  # 逐个关闭过期会话
            await self._close_peer(peer)

        try:
            await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type=sdp_type))
            LOGGER.debug("[webrtc] remote set source=%s", source_id)
            selected_codec = self._prefer_codec(pc)  # 首选编码
            answer = await pc.createAnswer()  # 本端应答
            LOGGER.debug("[webrtc] answer source=%s codec=%s", source_id, selected_codec)
            await pc.setLocalDescription(answer)
            LOGGER.debug("[webrtc] local set source=%s", source_id)
            # 非 trickle：answer 必须带上候选，否则浏览器无法直连设备
            await self._wait_for_ice(pc, _ICE_TIMEOUT_S)
            LOGGER.debug("[webrtc] ice done source=%s", source_id)
            local = pc.localDescription  # 本端 SDP
            if local is None:
                raise RuntimeError("本端 SDP 未生成")
        except Exception as exc:  # noqa: BLE001 - 协商失败要回收资源
            await self.close(session_id)  # 回收失败会话
            LOGGER.warning("WebRTC 协商失败 source=%s: %s", source_id, exc)
            raise AppError(
                422,
                ErrorCode.VALIDATION_ERROR,
                f"WebRTC 协商失败: {exc}",
                {"source_id": source_id},
            ) from exc

        self._bind_events(peer)
        self._publish(
            "WebRTC 预览已建立",
            {"session_id": session_id, "source_id": spec.id},
        )
        return {
            "session_id": session_id,
            "source_id": source_id,
            "type": local.type,
            "sdp": local.sdp,
            "ice": "host",
            "codec": selected_codec,
            "bitrate_kbps": self._cfg.rtsp.webrtc_bitrate_kbps,
            "max_sessions": self.max_sessions,
        }

    async def close(self, session_id: str) -> bool:
        """关闭并移除指定会话，返回是否存在。"""
        peer = self._sessions.pop(session_id, None)  # 移除并取得会话
        if peer is None:
            return False
        await self._close_peer(peer)
        return True

    async def _close_peer(self, peer: PeerSession) -> None:
        """关闭一个会话；不持有管理锁，避免 aiortc 关闭异常时卡死新 offer。"""

        try:
            peer.track.stop()
        except Exception:
            pass
        try:
            await peer.pc.close()
        except Exception:  # pragma: no cover - 关闭失败不应影响调用方
            LOGGER.debug("关闭 PeerConnection 失败", exc_info=True)
        self._publish(
            "WebRTC 预览已关闭",
            {"session_id": peer.session_id, "source_id": peer.source_id},
        )

    async def close_all(self) -> None:
        """关闭全部会话并取消清理任务。"""
        for session_id in list(self._sessions):  # 遍历会话快照
            await self.close(session_id)
        if self._janitor is not None:
            self._janitor.cancel()
            try:
                await self._janitor
            except (asyncio.CancelledError, Exception):
                pass
            self._janitor = None  # 清空清理任务引用

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _prefer_codec(self, pc) -> str:
        """把视频协商限定到指定编码，优先 H.264（aiortc VP8 上限仅 1.5 Mbps）。

        仅在浏览器 offer 中也包含目标编码时生效，否则保持 auto，避免协商失败。
        """

        preference = (self._cfg.rtsp.webrtc_codec or "auto").lower()  # 编码偏好
        if preference not in ("h264", "vp8"):
            return "auto"
        target = f"video/{preference}"  # 目标编码 MIME
        for transceiver in pc.getTransceivers():  # 遍历媒体通道
            if transceiver.kind != "video":
                continue
            negotiated = getattr(transceiver, "_codecs", None) or []  # 已协商编码
            if not any(str(codec.mimeType).lower() == target for codec in negotiated):
                continue
            capabilities = RTCRtpSender.getCapabilities("video")  # 发送端能力
            if capabilities is None:
                continue
            preferred = [  # 目标编码能力列表
                codec
                for codec in capabilities.codecs  # 遍历可用编码
                if str(codec.mimeType).lower() == target
            ]
            if not preferred:
                continue
            transceiver.setCodecPreferences(preferred)
            return preference.upper()
        return "auto"

    @staticmethod
    async def _wait_for_ice(pc, timeout: float) -> None:
        """等待 ICE 收集完成，超时则使用已有候选继续（非 trickle 模式）。"""
        if pc.iceGatheringState == "complete":
            return
        loop = asyncio.get_running_loop()  # 当前事件循环
        future = loop.create_future()  # 等待 ICE 完成的 future

        @pc.on("icegatheringstatechange")
        def _on_change() -> None:
            """ICE 状态回调：收集完成时唤醒等待 future。"""
            if pc.iceGatheringState == "complete" and not future.done():
                future.set_result(None)

        try:
            await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            # 非 trickle 模式下允许只带已收集到的候选继续；
            # 局域网 host candidate 通常毫秒级完成。
            LOGGER.debug("ICE 收集超时，使用当前候选")

    def _bind_events(self, peer: PeerSession) -> None:
        """绑定连接状态事件，失败或关闭时异步回收会话。"""
        pc = peer.pc  # 该会话的连接

        @pc.on("connectionstatechange")
        def _on_state() -> None:
            """更新会话状态，并在 failed/closed 时调度关闭。"""
            peer.state = pc.connectionState  # 同步连接状态
            if pc.connectionState in ("failed", "closed"):
                asyncio.ensure_future(self.close(peer.session_id))

    def _ensure_janitor(self) -> None:
        """确保空闲清理任务在运行。"""
        if self._janitor is not None and not self._janitor.done():
            return
        self._janitor = asyncio.ensure_future(self._janitor_loop())  # 启动清理任务

    async def _janitor_loop(self) -> None:
        """周期回收空闲会话；会话清空后退出，并在退出时重置任务引用。"""
        try:
            while True:
                await asyncio.sleep(_JANITOR_INTERVAL_S)
                async with self._lock:
                    stale = self._pop_stale_locked()  # 过期会话列表
                for peer in stale:  # 逐个关闭过期会话
                    await self._close_peer(peer)
                if not self._sessions:
                    break
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover
            LOGGER.exception("WebRTC 清理任务异常")
        finally:
            # 任务可能因“会话暂时为空”而正常结束；后续新会话必须能重新启动清理器。
            self._janitor = None  # 重置任务引用

    def _pop_stale_locked(self) -> list[PeerSession]:
        """在锁内只做集合操作；PeerConnection 的关闭放到锁外执行。"""

        now = time.time()  # 当前时间
        stale: list[PeerSession] = []  # 过期会话列表
        for session_id, peer in list(self._sessions.items()):  # 遍历会话快照
            last_activity = max(peer.created_at, peer.track.last_frame_at)  # 最近活动时间
            if now - last_activity > self._cfg.rtsp.webrtc_idle_timeout_s:
                self._sessions.pop(session_id, None)
                stale.append(peer)
        return stale

    def _publish(self, message: str, payload: dict[str, Any]) -> None:
        """发布 WebRTC 生命周期日志事件（仅开发人员可见）。"""
        if self._bus is None:
            return
        self._bus.publish(
            "log.event",
            {"source": "WebRtcPreview", "message": message, **payload, "ts": now_iso()},
            scope=DEVELOPER,
            source="WebRtcPreview",
        )
