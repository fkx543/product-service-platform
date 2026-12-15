"""aiohttp Application 键（避免字符串键带来的拼写与类型警告）。"""

from __future__ import annotations

# aiohttp 的 AppKey：强类型键，避免 app["ctx"] 这类字符串拼写错误
from aiohttp import web

# 依赖注入容器 ServiceContext
CTX = web.AppKey("ctx")
# WebSocket 事件中心 WebSocketHub
WS_HUB = web.AppKey("ws_hub")
# 保留期清理后台任务句柄
MAINTENANCE_TASK = web.AppKey("maintenance_task")
# 网络地址监听后台任务句柄
NETWORK_TASK = web.AppKey("network_task")
# UDP 设备发现广播器
DISCOVERY = web.AppKey("discovery")
