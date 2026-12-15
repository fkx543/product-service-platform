"""存储生命周期维护。

数据源状态已由 RtspClientPool 在状态跳变时主动推送，页面不再需要
0.5 秒一次的设备总览/完整遥测轮询，因此这里只保留低频维护任务。
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from .events import DEVELOPER

if TYPE_CHECKING:  # pragma: no cover
    from .context import ServiceContext

# 模块日志器
LOGGER = logging.getLogger("product_service.telemetry")


async def maintenance_loop(ctx: "ServiceContext", *, interval: float = 3600.0) -> None:
    """启动后立即并周期性执行保留期清理与数据库裁剪；异常记录后继续下一轮。"""
    while True:
        try:
            # 启动后先执行一次，避免保留期清理要等到一小时后才生效
            result = await asyncio.to_thread(ctx.storage.cleanup_retention)  # 清理结果统计
            if result.get("deleted"):
                ctx.bus.publish(
                    "log.event",
                    {
                        "source": "MediaStorageManager",
                        "message": f"生命周期清理完成，删除 {result['deleted']} 个过期文件",
                        "ts": None,
                    },
                    scope=DEVELOPER,
                    source="MediaStorageManager",
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover
            LOGGER.exception("maintenance loop failed")
        await asyncio.sleep(interval)
