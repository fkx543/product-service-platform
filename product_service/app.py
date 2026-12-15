"""aiohttp 应用装配与生命周期。"""

from __future__ import annotations

# asyncio：启动/取消后台任务、切换线程池
import asyncio
# logging：记录启动、关闭与恢复日志
import logging
# time：system.ready 事件中的时间戳
import time

# aiohttp Web 框架
from aiohttp import web

# 路由注册
from .api import setup_routes
# 配置类型
from .config import AppConfig
# 依赖注入：构造 ServiceContext
from .context import build_context
# Application 键，避免字符串拼写错误
from .keys import CTX, DISCOVERY, MAINTENANCE_TASK, NETWORK_TASK, WS_HUB
# 中间件：顺序即请求处理顺序
from .middleware import (
    error_middleware,
    request_context_middleware,
    security_headers_middleware,
)
# 遥测广播与保留期清理
from .telemetry import maintenance_loop
# 动态网络监听与 UDP 发现
from .network import DiscoveryBroadcaster, NetworkWatcher
# ISO 时间
from .utils import now_iso
# WebSocket 事件中心
from .ws import WebSocketHub

# 应用装配模块日志器
LOGGER = logging.getLogger("product_service.app")


def create_app(cfg: AppConfig) -> web.Application:
    """构建 ServiceContext 并装配 aiohttp 应用（中间件顺序、路由、生命周期钩子），返回可运行实例。"""
    # 先构造全部业务对象；此时不启动网络任务
    ctx = build_context(cfg)
    # 中间件按从外到内排列：安全头 → 请求上下文 → 错误
    app = web.Application(
        middlewares=[
            security_headers_middleware,
            request_context_middleware,
            error_middleware,
        ],
        # 请求体上限，防止超大上传耗尽内存
        client_max_size=cfg.server.max_request_bytes,
    )
    # 把依赖注入容器挂到 Application
    app[CTX] = ctx
    # WebSocket 事件中心
    app[WS_HUB] = WebSocketHub(ctx.bus)
    # 注册 REST/WS/静态资源路由
    setup_routes(app)
    # 启动/关闭钩子
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    # 记录装配结果，便于排查配置是否加载
    LOGGER.info("应用已装配: sources=%d aliases=%d", len(cfg.sources), len(cfg.storage.aliases))
    return app


async def _on_startup(app: web.Application) -> None:
    """启动钩子：初始化存储、后台恢复孤儿录制、发布 system.ready，并创建遥测/维护/网络监听任务。"""
    # 取出依赖容器
    ctx = app[CTX]
    # 事件总线绑定当前事件循环，之后可从任意线程安全投递
    ctx.bus.attach_loop(asyncio.get_running_loop())
    # 创建别名目录、清理过期 tmp 文件、加载外部目录
    ctx.storage.initialize()
    # 恢复扫描可能较慢，放到线程池，避免阻塞启动事件循环
    try:
        # 扫描上次异常退出留下的 rec_*.mp4，登记可播放文件
        # recovery 保存扫描/登记/恢复会话统计
        recovery = await asyncio.to_thread(ctx.recordings.recover_orphans)
    except Exception:  # pragma: no cover - 恢复失败不能阻止服务启动
        # 恢复失败只记录日志，不能阻止主服务启动
        LOGGER.exception("录制文件恢复失败")
        recovery = {"scanned": 0, "registered": 0, "recordings": []}
    # 有扫描/恢复结果时给开发人员发一条日志事件
    if recovery.get("scanned") or recovery.get("recordings"):
        ctx.bus.publish(
            "log.event",
            {
                # 事件来源
                "source": "VideoRecorder",
                # 汇总扫描、登记、恢复会话数
                "message": (
                    f"启动恢复: 扫描 {recovery.get('scanned', 0)} 个文件, "
                    f"登记 {recovery.get('registered', 0)} 个, "
                    f"恢复 {len(recovery.get('recordings') or [])} 个会话"
                ),
                # 事件时间
                "ts": now_iso(),
            },
            # 仅开发人员可见
            scope="developer",
            source="VideoRecorder",
        )
    # 通知前端服务已就绪
    ctx.bus.publish(
        "system.ready",
        {
            # 产品服务版本
            "version": __import__("product_service").__version__,
            # 启动时间
            "started_at": now_iso(),
            # Unix 时间戳
            "time": time.time(),
            # 本次启动恢复的录制会话数
            "recovered_recordings": len(recovery.get("recordings") or []),
        },
        source="Service",
    )
    # 每小时保留期清理与数据库 prune
    app[MAINTENANCE_TASK] = asyncio.create_task(maintenance_loop(ctx), name="maintenance")

    async def _on_network_change() -> None:
        """网络地址变化回调：关闭全部 WebRTC 会话促使浏览器重新 offer，不触碰采集与录制。"""
        # 地址变化后旧 SDP 的 host candidate 失效，关闭会话让浏览器重新 offer。
        # 注意：只关闭 WebRTC，不重启 product-service / RecordingSession，
        # 因此正在写入的录像文件不会中断。
        await ctx.webrtc.close_all()

    # 每 3 秒比较网卡地址；DHCP 换网/续租后触发浏览器重连。
    app[NETWORK_TASK] = asyncio.create_task(
        NetworkWatcher(ctx.cfg, ctx.bus, _on_network_change).run(),
        name="network-watcher",
    )
    # 只有开启 discovery 才启动 UDP 广播线程
    if ctx.cfg.network.discovery:
        # UDP 37020 广播设备 ID/主机名/当前 IP，供 Windows 端发现。
        # 发现广播器实例
        broadcaster = DiscoveryBroadcaster(
            ctx.cfg, port=ctx.cfg.network.discovery_port
        )
        # 启动后台线程
        broadcaster.start()
        # 保存引用，退出时停止
        app[DISCOVERY] = broadcaster
        # 记录发现服务启动参数
        LOGGER.info(
            "UDP 设备发现已启动: port=%s hostname=%s",
            ctx.cfg.network.discovery_port,
            ctx.cfg.network.hostname or "auto",
        )
    # 启动完成日志
    LOGGER.warning("服务已启动: storage=%s", ctx.cfg.storage_root)


async def _on_cleanup(app: web.Application) -> None:
    """退出钩子：取消后台任务、停止 UDP 发现并依次关闭 WebRTC/录制/采集池，异常只记录不阻断退出。"""
    # 取出依赖容器
    ctx = app[CTX]
    # 先取消周期性任务，避免关闭过程中继续发布事件或写库
    # key 为待取消任务的 Application 键
    for key in (MAINTENANCE_TASK, NETWORK_TASK):
        # 取出任务句柄；未启动时为空
        task = app.get(key)
        if task is not None:
            # 请求取消
            task.cancel()
            try:
                # 等待任务真正结束
                await task
            except (asyncio.CancelledError, Exception):
                # 取消/异常都不影响后续关闭步骤
                pass
    # 停止 UDP 发现线程
    # 发现广播器；未启用时为 None
    broadcaster = app.get(DISCOVERY)
    if broadcaster is not None:
        try:
            broadcaster.stop()
        except Exception:
            LOGGER.exception("停止 UDP 发现失败")
    # 先关 WebRTC，释放浏览器连接和编码资源
    LOGGER.warning("正在停止录制与采集会话...")
    try:
        await ctx.webrtc.close_all()
    except Exception:
        LOGGER.exception("关闭 WebRTC 会话失败")
    # 再停止所有录制，让 ffmpeg 写完 moov
    try:
        await asyncio.to_thread(ctx.recordings.stop_all, timeout=6.0)
    except Exception:
        LOGGER.exception("停止录制失败")
    # 最后关闭 RTSP 采集池
    try:
        await asyncio.to_thread(ctx.pool.close_all)
    except Exception:
        LOGGER.exception("关闭采集池失败")

    # 停止完成日志
    LOGGER.warning("服务已停止")
