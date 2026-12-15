"""RtspClientPool：按 source 复用受控接收会话。

关键工程点：
- 每个 source 至多一个采集线程，预览、快照、录制共享同一解码结果，避免重复拉流；
- 连接数受 ``rtsp.max_sessions`` 限制，超限返回明确的池耗尽错误；
- 断流/超时自动指数退避重连，并维护状态机与统计；
- 预览由 WebRTC 直接消费帧，不为每个浏览器复制解码器；
- 帧通过有界队列分发给录制器，慢消费者只丢旧帧，不拖慢采集。
"""

from __future__ import annotations

import queue
import threading
import time
from collections import deque
from typing import Any

from .config import AppConfig, SourceConfig
from .errors import AppError, ErrorCode, not_found
from .events import DEVELOPER, PUBLIC, EventBus
from .frame_sources import FramePacket, create_grabber
from .utils import to_iso


class SourceState:
    """采集会话状态常量。"""
    #IDLE: 未启动或已停止；CONNECTING: 正在连接；ONLINE: 已连接并抓帧；RECONNECTING: 断流后重连中；STOPPED: 已停止。
    IDLE = "IDLE"
    CONNECTING = "CONNECTING"
    ONLINE = "ONLINE"
    RECONNECTING = "RECONNECTING"
    STOPPED = "STOPPED"


class SourceSession:
    """单数据源采集会话：独立线程抓帧、指数退避重连、按需 JPEG 编码与多消费者分发。"""
    def __init__(self, spec: SourceConfig, cfg: AppConfig, bus: EventBus, url: str) -> None:
        """初始化锁、条件变量、统计、预览缓存与订阅者列表。"""
        self.spec = spec
        self.url = url
        self.cfg = cfg
        self._bus = bus
        self._lock = threading.RLock()
        self._frame_cond = threading.Condition(self._lock)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._grabber = None
        self._state = SourceState.IDLE
        self._state_since = time.time()
        self._last_error: str | None = None
        self._mode = spec.kind.upper()
        self._latest_frame: FramePacket | None = None
        self._subscribers: list[queue.Queue[FramePacket]] = []
        self._started_at = time.time()
        self._last_used = time.time()
        self._last_consumer = 0.0
        self._stats = {
            "frames": 0,
            "read_failures": 0,
            "timeouts": 0,
            "dropped": 0,
            "reconnects": 0,
            "subscriber_drops": 0,
        }
        self._fps_marks: deque[float] = deque(maxlen=240)

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> "SourceSession":
        """幂等启动采集线程并置为 CONNECTING。"""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self
            self._stop_event.clear()
            self._set_state_locked(SourceState.CONNECTING)
            self._thread = threading.Thread(
                target=self._run,
                name=f"source-{self.spec.id}",
                daemon=True,
            )
            self._thread.start()
        return self

    def stop(self, *, timeout: float = 6.0) -> None:
        """置停止标志并等待线程退出；超时则关闭抓帧器再等待一次。"""
        self._stop_event.set()
        with self._lock:
            thread = self._thread
            grabber = self._grabber
        if thread is None:
            self._set_state(SourceState.STOPPED)
            return
        thread.join(timeout=timeout)
        # join 超时后先关闭 grabber 打断阻塞中的 read，再补一次等待
        if thread.is_alive() and grabber is not None:
            # 尝试释放阻塞中的 read；随后再等待一次
            try:
                grabber.close()
            except Exception:
                pass
            thread.join(timeout=2.0)
        with self._lock:
            self._thread = None
        self._set_state(SourceState.STOPPED)

    @property
    def alive(self) -> bool:
        """线程存活且未处于 STOPPED。"""
        with self._lock:
            return self._thread is not None and self._thread.is_alive() and self._state != SourceState.STOPPED

    @property
    def state(self) -> str:
        """返回当前状态（加锁读取）。"""
        with self._lock:
            return self._state

    @property
    def subscriber_count(self) -> int:
        """返回帧订阅者数量。"""
        with self._lock:
            return len(self._subscribers)

    def touch(self) -> None:
        """刷新最近使用时间，供池回收判断。"""
        with self._lock:
            self._last_used = time.time()

    def _set_state(self, state: str, error: str | None = None) -> None:
        """加锁更新状态并广播。"""
        with self._lock:
            self._set_state_locked(state, error)

    def _set_state_locked(self, state: str, error: str | None = None) -> None:
        """状态机核心：记录切换时间与错误，并发布摘要、状态与日志事件。"""
        previous = self._state
        self._state = state
        self._state_since = time.time()
        if state == SourceState.ONLINE:
            # 连接成功后清掉上一次断流错误，避免“已在线但仍显示旧错误”。
            self._last_error = None
        elif error is not None:
            self._last_error = error
        #当某路 RTSP 视频源的运行状态发生实际跳变时，通过内部的事件总线（Event Bus）向外广播最新的状态摘要，通知 Web 控制台前端等订阅者实时刷新界面。
        if previous != state:
            self._bus.publish(
                "source.summary",
                self._summary_locked(),
                scope=PUBLIC,
                source="RtspClientPool",#标明事件生产者身份
            )
            #当视频源状态发生变化时，除了向外发送面向普通界面的“摘要信息”外，还会同步向内部调试通道推送一份完整的底层诊断快照（State Snapshot）
            self._bus.publish(
                "source.state",
                self._snapshot_locked(),
                scope=DEVELOPER,
                source="RtspClientPool",
            )
            #向 Web 控制台的“开发者实时日志终端”推送人类可读的运维审计日志。
            if state in (SourceState.ONLINE, SourceState.RECONNECTING, SourceState.STOPPED):
                level = "INFO" if state in (SourceState.ONLINE, SourceState.STOPPED) else "WARNING"
                self._bus.publish(
                    "log.event" if level == "INFO" else "log.error",
                    {
                        "source": "RtspClientPool",
                        "message": f"[{self.spec.id}] 状态 -> {state}" + (f": {error}" if error else ""),
                        "ts": to_iso(time.time()),
                    },
                    scope=DEVELOPER,
                    source="RtspClientPool",
                )

    # ------------------------------------------------------------------
    # 采集线程
    # ------------------------------------------------------------------
    def _run(self) -> None:
        """采集线程主循环：打开抓帧器、读帧、断流后退避重连，退出时置 STOPPED。"""
        #backoff 初始值来自配置，后续指数退避并封顶，避免故障源持续快速重连刷满日志
        backoff = self.cfg.rtsp.reconnect_initial_s
        while not self._stop_event.is_set():
            grabber = None
            try:
                # 每次重连都从 CONNECTING 重新走状态机，ONLINE 只在 open 成功后置位
                self._set_state(SourceState.CONNECTING)
                grabber = create_grabber(self.spec, self.cfg, self.url)
                grabber.open()
                with self._lock:
                    self._grabber = grabber
                    self._mode = grabber.mode
                self._set_state(SourceState.ONLINE)
                backoff = self.cfg.rtsp.reconnect_initial_s
                #只要停止信号尚未被触发，就持续执行循环
                while not self._stop_event.is_set():
                    packet = grabber.read()
                    if packet is None:
                        with self._lock:
                            self._stats["read_failures"] += 1
                            self._stats["dropped"] += 1
                        raise RuntimeError("读取视频帧失败（断流或解码超时）")
                    self._ingest(packet)
            except Exception as exc:  # noqa: BLE001 - 采集线程必须自愈
                message = str(exc) or exc.__class__.__name__
                if self._stop_event.is_set():
                    break
                self._set_state(SourceState.RECONNECTING, message)
                with self._lock:
                    self._stats["reconnects"] += 1
            finally:
                if grabber is not None:
                    try:
                        grabber.close()
                    except Exception:
                        pass
                with self._lock:
                    self._grabber = None

            if self._stop_event.is_set():
                break
            # 指数退避并封顶，避免故障源持续快速重连刷满日志
            self._stop_event.wait(backoff)
            backoff = min(self.cfg.rtsp.reconnect_max_s, backoff * 2.0)

        self._set_state(SourceState.STOPPED)
#每当后台采集线程从 grabber.read() 拿到一帧新画面，就会立刻调用它，将单路视频流同时分发给多种不同消费模式的下游模块（如单帧抓拍接口、Web 控制台实时预览流、AI 推理任务）
    def _ingest(self, packet: FramePacket) -> None:
        """更新最新帧与统计，并向有界订阅队列投递（满则丢旧帧）。"""
        now = time.time()
        with self._lock:
            self._latest_frame = packet
            self._stats["frames"] += 1
            self._fps_marks.append(now)
            self._last_used = now
            self._frame_cond.notify_all()
            subscribers = list(self._subscribers)

        for sub in subscribers:
            try:
                sub.put_nowait(packet)
            except queue.Full:
                try:
                    sub.get_nowait()
                except queue.Empty:
                    pass
                try:
                    sub.put_nowait(packet)
                except queue.Full:  # pragma: no cover
                    pass
                with self._lock:
                    self._stats["subscriber_drops"] += 1

    # ------------------------------------------------------------------
    # 消费接口
    # ------------------------------------------------------------------
    def wait_for_frame(self, timeout: float | None = None) -> FramePacket | None:
        """条件变量等待最新帧；超时若有旧帧仍返回，否则返回 None。"""
        timeout = self.cfg.rtsp.snapshot_timeout_s if timeout is None else timeout
        #monotonic 用于计算剩余时间，避免系统时间调整导致的误判
        deadline = time.monotonic() + max(0.0, timeout)
        #_frame_cond 条件变量用于在采集线程和消费线程之间同步帧的可用性。消费者线程在这里等待，直到有新帧到达或者超时。
        with self._frame_cond:
            while True:
                if self._latest_frame is not None and time.time() - self._latest_frame.ts <= 2.0:
                    self._last_consumer = time.time()
                    return self._latest_frame
                if self._state in (SourceState.STOPPED, SourceState.RECONNECTING):
                    # 重连期间仍等待，给恢复留出窗口
                    pass
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if self._latest_frame is not None:
                        # 超时但存在旧帧：宁可返回可解码帧，也不让抓拍失败
                        return self._latest_frame
                    with self._lock:
                        self._stats["timeouts"] += 1
                    return None
                # 每 250ms 醒一次，便于及时响应停止与超时
                self._frame_cond.wait(min(remaining, 0.25))
    #subscribe_frames 和 unsubscribe_frames 方法用于管理帧的订阅者队列。每个订阅者都有一个有界队列，用于接收采集线程分发的帧数据。订阅者可以通过调用 subscribe_frames 方法注册自己的队列，并在不再需要时调用 unsubscribe_frames 方法取消订阅。
    def subscribe_frames(self, *, maxsize: int = 2) -> queue.Queue[FramePacket]:
        """创建有界帧队列并登记订阅者。"""
        sub: queue.Queue[FramePacket] = queue.Queue(maxsize=maxsize)
        with self._lock:
            self._subscribers.append(sub)
            self._last_consumer = time.time()
        return sub

    def unsubscribe_frames(self, sub: queue.Queue[FramePacket]) -> None:
        """移除帧队列订阅。"""
        with self._lock:
            if sub in self._subscribers:
                self._subscribers.remove(sub)

    # ------------------------------------------------------------------
    # 状态快照
    # ------------------------------------------------------------------
    
    def _fps_locked(self) -> float:
        """统计最近 1 秒帧数作为实时 FPS（调用方持锁）。"""
        cutoff = time.time() - 1.0
        while self._fps_marks and self._fps_marks[0] < cutoff:
            self._fps_marks.popleft()
        return float(len(self._fps_marks))

    def _summary_locked(self) -> dict[str, Any]:
        """构造普通用户可见摘要（不含地址与统计细节）。"""
        frame = self._latest_frame
        return {
            "source_id": self.spec.id,
            "label": self.spec.label,
            "kind": self.spec.kind,
            "state": self._state,
            "connected": self._state == SourceState.ONLINE,
            "last_error": self._last_error,
            # 分辨率/帧率属于非敏感运行信息，普通用户页脚也需要显示
            "width": frame.width if frame else self.spec.width,
            "height": frame.height if frame else self.spec.height,
            "fps": self._fps_locked(),
            "timestamp": round(frame.ts, 3) if frame else None,
        }

    def _snapshot_locked(self) -> dict[str, Any]:
        """构造开发人员完整状态快照（含统计与时间戳）。"""
        frame = self._latest_frame
        return {
            "source_id": self.spec.id,
            "label": self.spec.label,
            "kind": self.spec.kind,
            "state": self._state,
            "connected": self._state == SourceState.ONLINE,
            "mode": self._mode,
            "url": self.url if self.spec.kind == "rtsp" else None,
            "width": frame.width if frame else self.spec.width,
            "height": frame.height if frame else self.spec.height,
            "fps": self._fps_locked(),
            "frame_no": frame.index if frame else 0,
            "timestamp": round(frame.ts, 3) if frame else None,
            "last_frame_at": to_iso(frame.ts) if frame else None,
            "state_since": to_iso(self._state_since),
            "started_at": to_iso(self._started_at),
            "last_consumer_ts": round(self._last_consumer, 3),
            "last_error": self._last_error,
            "stats": {
                **self._stats,
                "subscribers": len(self._subscribers),
            },
        }

    def snapshot(self) -> dict[str, Any]:
        """加锁返回完整状态快照。"""
        with self._lock:
            return self._snapshot_locked()

    def summary(self) -> dict[str, Any]:
        """加锁返回摘要。"""
        with self._lock:
            return self._summary_locked()


class RtspClientPool:
    """受控采集池：按 source 复用会话，处理独占组冲突与最大会话数限制。

    设计目标：
    - 同一个 ``source_id`` 只保留一个 ``SourceSession``，让预览、快照和录制
      共享同一条 RTSP/摄像头采集链路，避免重复拉流与摄像头争用。
    - 所有对 ``_sessions`` 的增删查、独占组判定和容量判定都在 ``_lock`` 内完成，
      防止两个并发请求同时通过检查后创建出超出上限的会话。
    - 会话自身的抓帧线程、重连退避和状态机由 ``SourceSession`` 负责；本类只做
      生命周期管理和对外查询接口。

    并发约束：
    - ``_lock`` 是可重入锁，只保护会话表与池级判定，不负责帧数据同步。
    - 离开 ``_lock`` 后再读取会话对象时，仍通过 ``alive``/``snapshot()`` 等
      自身带锁的方法判断状态，避免读到半更新的会话。
    """

    def __init__(self, cfg: AppConfig, bus: EventBus, registry) -> None:
        """初始化采集池。

        Args:
            cfg: 全局配置，主要读取 ``cfg.rtsp.max_sessions`` 等池参数。
            bus: 事件总线，创建 ``SourceSession`` 时传入，用于发布状态事件。
            registry: 数据源注册表，用于查找源定义和解析 RTSP 地址。
        """
        self._cfg = cfg  # 全局应用配置（连接池上限、超时等）
        self._bus = bus  # 事件总线，供每个会话发布状态与日志事件
        self._registry = registry  # 数据源注册表，负责源定义与 URL 解析
        self._sessions: dict[str, SourceSession] = {}  # source_id -> 当前采集会话
        self._lock = threading.RLock()  # 保护会话表与池级判定的可重入锁

    # ------------------------------------------------------------------
    def current(self, source_id: str) -> SourceSession | None:
        """返回指定源当前登记的会话，不判断其是否仍然存活。

        仅供需要观察旧会话状态的内部逻辑使用；要拿可用会话请用 ``get()``
        或 ``find()``，否则可能拿到已经 stop、但尚未从表中清理的对象。

        Args:
            source_id: 数据源标识。

        Returns:
            当前登记的会话；不存在时返回 ``None``。
        """
        with self._lock:  # 读取会话表时持锁，避免与创建/删除并发
            return self._sessions.get(source_id)  # 可能包含已停止的旧会话

    def ensure(self, source_id: str, *, url_override: str | None = None) -> SourceSession:
        """确保指定数据源有一个可复用的采集会话。

        处理顺序：
        1. 通过注册表检查源是否存在，并解析出实际使用的 RTSP 地址。
        2. 若传入 ``url_override``，把新地址写回注册表，后续请求沿用。
        3. 已存在同 URL 且存活的会话则刷新使用时间并直接复用。
        4. URL 变化或旧会话已停止时，先停止并移除旧会话。
        5. 检查 ``exclusive_group``：同一物理设备不允许被两种采集方式同时打开；
           正在录制或 RTSP 会话在线时拒绝切换，否则停止冲突会话。
        6. 检查最大会话数，避免无限制占用连接/解码资源。
        7. 创建并启动新会话，登记到会话表后返回。

        Args:
            source_id: 数据源标识。
            url_override: 可选的运行时 RTSP 地址覆盖值。

        Returns:
            可直接使用的 ``SourceSession``。

        Raises:
            AppError: 源不存在、独占组冲突或连接池已满时抛出。
        """
        spec = self._registry.get(source_id)  # 源定义；同时检查源是否存在
        url = (url_override or self._registry.effective_url(spec)).strip()  # 实际使用的 RTSP 地址
        if url_override:
            # 运行时覆盖要写回注册表，确保后续查询和新建会话看到同一地址
            self._registry.set_url(source_id, url_override)
            url = url_override

        with self._lock:  # 会话复用、冲突释放和容量判定必须原子完成
            existing = self._sessions.get(source_id)  # 当前登记的旧会话
            if existing is not None:
                if existing.url != url or not existing.alive:
                    # 地址变化或旧会话已停止：先回收，再按新参数重建
                    existing.stop()
                    self._sessions.pop(source_id, None)
                else:
                    # 地址一致且存活：复用会话，只刷新最近使用时间
                    existing.touch()
                    return existing

            # 同一物理摄像头不能同时被本机直连和 RTSP 拉流打开：
            # 共享 exclusive_group 的旧会话先释放，避免摄像头竞争导致 1 FPS。
            # 独占组冲突在池锁内判定，避免两个请求同时通过检查
            conflicts: list[SourceSession] = []  # 与当前源共享独占组的其他会话
            if spec.exclusive_group:
                conflicts = [
                    session
                    for sid, session in self._sessions.items()
                    if sid != source_id  # 排除当前源自身
                    and session.spec.exclusive_group == spec.exclusive_group  # 同一物理设备
                    and session.alive  # 只处理仍存活的会话
                ]
                if any(session.subscriber_count > 0 for session in conflicts):
                    # 有订阅者说明录制或预览正在消费该会话，不能强行抢占设备
                    raise AppError(
                        409,
                        ErrorCode.CONFLICT,
                        "同一摄像头正在录制，请先停止录制后再切换数据源",
                    )
                if any(
                    session.spec.kind == "rtsp" and session.state == SourceState.ONLINE
                    for session in conflicts
                ):
                    # RTSP 推流会话在线时切本机直连会与 FFmpeg 争用摄像头，直接拒绝
                    raise AppError(
                        409,
                        ErrorCode.CONFLICT,
                        "同一摄像头正在通过 RTSP 推流采集；请先停止 rtsp_camera_pusher.py，"
                        "再切换本机摄像头直连，避免两路争用导致 1 FPS",
                    )
                for session in conflicts:
                    # 没有订阅者且不在线的冲突会话可以安全释放
                    self._sessions.pop(session.spec.id, None)
                    session.stop()

            active = [session for session in self._sessions.values() if session.alive]  # 当前存活会话
            if len(active) >= self._cfg.rtsp.max_sessions:
                # 容量检查放在创建前，避免创建后再回滚造成线程泄漏
                raise AppError(
                    409,
                    ErrorCode.POOL_EXHAUSTED,
                    f"RTSP 连接池已满 ({len(active)}/{self._cfg.rtsp.max_sessions})，请先关闭其他数据源",
                    {
                        "active": len(active),  # 当前存活数
                        "max_sessions": self._cfg.rtsp.max_sessions,  # 配置上限
                        "sources": [session.spec.id for session in active],  # 占用中的源
                    },
                )

            session = SourceSession(spec, self._cfg, self._bus, url)  # 新建采集会话
            self._sessions[source_id] = session  # 先登记，确保并发请求能看到它
            session.start()  # 启动抓帧线程（内部立即返回，不阻塞池锁）
        return session

    def get(self, source_id: str) -> SourceSession:
        """取存活会话；不存在或已停止时抛出不可用错误。

        与 ``find()`` 的区别：本方法面向“必须马上使用”的调用方，拿不到可用
        会话就抛错，避免调用方继续对已停止对象投递帧或订阅。

        Args:
            source_id: 数据源标识。

        Returns:
            仍存活的 ``SourceSession``。

        Raises:
            AppError: 会话未建立或已停止时返回 404 ``SOURCE_UNAVAILABLE``。
        """
        with self._lock:  # 只保护会话表读取，不持锁执行 I/O
            session = self._sessions.get(source_id)  # 当前登记会话
        if session is None or not session.alive:
            raise not_found(f"数据源会话未建立: {source_id}", ErrorCode.SOURCE_UNAVAILABLE)
        return session

    def find(self, source_id: str) -> SourceSession | None:
        """取存活会话，不存在或已停止时返回 ``None``。

        用于清理、退订等允许“目标已消失”的场景，不抛错。

        Args:
            source_id: 数据源标识。

        Returns:
            存活会话；不存在时返回 ``None``。
        """
        with self._lock:  # 读取会话表时持锁
            session = self._sessions.get(source_id)  # 当前登记会话
        return session if session is not None and session.alive else None

    def close(self, source_id: str) -> bool:
        """停止并移除指定源会话。

        先从会话表移除，再在锁外调用 ``stop()``，避免长时间持锁影响其他源。

        Args:
            source_id: 数据源标识。

        Returns:
            找到并移除了会话返回 ``True``，否则返回 ``False``。
        """
        with self._lock:  # 原子地摘除会话，防止并发 ensure 复用
            session = self._sessions.pop(source_id, None)  # 被移除的会话
        if session is None:
            return False
        session.stop()  # 停止抓帧线程并释放采集资源
        return True

    def close_all(self) -> None:
        """停止并清空全部会话，通常用于服务退出或重载配置。"""
        with self._lock:  # 先取快照并清空表，避免持锁等待每个会话退出
            sessions = list(self._sessions.values())  # 待停止会话快照
            self._sessions.clear()  # 清空登记表
        for session in sessions:
            session.stop()  # 逐个停止，允许每个会话自行收尾

    # ------------------------------------------------------------------
    def wait_for_frame(self, source_id: str, timeout: float | None = None) -> FramePacket | None:
        """在指定源上等待一帧最新画面。

        Args:
            source_id: 数据源标识。
            timeout: 最长等待秒数；``None`` 时使用会话默认快照超时。

        Returns:
            可解码的 ``FramePacket``；超时且无旧帧时返回 ``None``。
        """
        return self.get(source_id).wait_for_frame(timeout)

    def subscribe_frames(self, source_id: str, *, maxsize: int = 2) -> queue.Queue[FramePacket]:
        """为指定源创建有界帧订阅队列，供录制器等消费者读取。

        Args:
            source_id: 数据源标识。
            maxsize: 队列容量；满时由会话丢弃旧帧，避免拖慢采集。

        Returns:
            新创建的帧队列。
        """
        return self.get(source_id).subscribe_frames(maxsize=maxsize)

    def unsubscribe_frames(self, source_id: str, sub: queue.Queue[FramePacket]) -> None:
        """取消指定源的帧订阅。

        源已关闭或队列已被移除时安全忽略，便于消费者在异常路径统一清理。

        Args:
            source_id: 数据源标识。
            sub: 之前由 ``subscribe_frames`` 创建的队列。
        """
        session = self.find(source_id)  # 允许源已关闭的场景
        if session is not None:
            session.unsubscribe_frames(sub)

    # ------------------------------------------------------------------
    def states(self) -> list[dict[str, Any]]:
        """返回全部存活会话的完整状态快照。

        Returns:
            每个会话的 ``snapshot()`` 结果列表；已停止会话被过滤。
        """
        with self._lock:  # 复制会话列表，避免序列化时持锁
            sessions = list(self._sessions.values())  # 当前登记会话快照
        return [session.snapshot() for session in sessions if session.alive]

    def summaries(self) -> list[dict[str, Any]]:
        """返回全部存活会话的摘要，供普通用户界面使用。

        Returns:
            每个会话的 ``summary()`` 结果列表；已停止会话被过滤。
        """
        with self._lock:  # 复制会话列表，避免序列化时持锁
            sessions = list(self._sessions.values())  # 当前登记会话快照
        return [session.summary() for session in sessions if session.alive]

    def summary(self) -> dict[str, Any]:
        """汇总池指标，并以最近消费者优先选出主源。

        主源选择规则：
        1. 优先从已连接会话中选；
        2. 没有已连接会话时退回全部会话；
        3. 用 ``last_consumer_ts`` 选择最近被预览/快照/录制消费的源。

        Returns:
            包含容量、主源、聚合计数和完整状态列表的字典。
        """
        states = self.states()  # 全部存活会话的完整状态
        connected = [state for state in states if state["connected"]]  # 已连接会话
        candidates = connected or states  # 主源候选：优先已连接
        primary = max(candidates, key=lambda state: state.get("last_consumer_ts", 0)) if candidates else None  # 最近被消费的源
        return {
            "max_sessions": self._cfg.rtsp.max_sessions,  # 配置的最大会话数
            "active_sessions": len(states),  # 当前存活会话数
            "connected": bool(primary and primary["connected"]),  # 主源是否在线
            "primary_source": primary["source_id"] if primary else None,  # 主源标识
            "fps": primary["fps"] if primary else 0.0,  # 主源实时帧率
            "timeouts": sum(state["stats"]["timeouts"] for state in states),  # 累计等待超时
            "dropped": sum(state["stats"]["dropped"] for state in states),  # 累计丢帧
            "read_failures": sum(state["stats"]["read_failures"] for state in states),  # 累计读失败
            "reconnects": sum(state["stats"]["reconnects"] for state in states),  # 累计重连次数
            "states": states,  # 每个会话的完整状态
        }

    def primary_state(self) -> dict[str, Any] | None:
        """返回主源状态，选择规则与 ``summary()`` 一致。

        Returns:
            主源状态字典；池为空时返回 ``None``。
        """
        states = self.states()  # 全部存活会话状态
        if not states:
            return None
        connected = [state for state in states if state["connected"]]  # 已连接会话
        candidates = connected or states  # 主源候选：优先已连接
        return max(candidates, key=lambda state: state.get("last_consumer_ts", 0))  # 最近被消费的源
