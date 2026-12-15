"""服务组件装配（依赖注入）。"""

from __future__ import annotations

from dataclasses import dataclass

from .config import AppConfig
from .db import Registry
from .events import EventBus
from .frame_sources import SourceRegistry
from .logging_setup import configure_logging
from .playback import PlaybackService
from .recorder import RecordingManager
from .rtsp_pool import RtspClientPool
from .service import ProductServicePort
from .snapshot import SnapshotService
from .storage import StorageManager
from .webrtc import WebRtcPreviewManager


@dataclass
class ServiceContext:
    """服务组件容器。"""

    cfg: AppConfig
    bus: EventBus
    registry: Registry
    storage: StorageManager
    sources: SourceRegistry
    pool: RtspClientPool
    snapshots: SnapshotService
    recordings: RecordingManager
    playback: PlaybackService
    webrtc: WebRtcPreviewManager
    service: ProductServicePort


def build_context(cfg: AppConfig) -> ServiceContext:
    """按依赖顺序构造全部组件并返回上下文。"""
    cfg.storage_root.mkdir(parents=True, exist_ok=True)
    configure_logging(cfg)

    bus = EventBus()
    registry = Registry(cfg.db_path)
    storage = StorageManager(cfg.storage, registry, bus)
    sources = SourceRegistry(cfg)
    pool = RtspClientPool(cfg, bus, sources)
    snapshots = SnapshotService(cfg, pool, storage, bus)
    recordings = RecordingManager(
        cfg=cfg,
        pool=pool,
        storage=storage,
        bus=bus,
        registry=registry,
        source_registry=sources,
    )
    playback = PlaybackService(storage)
    webrtc = WebRtcPreviewManager(cfg, sources, pool, bus)
    service = ProductServicePort(
        cfg=cfg,
        bus=bus,
        registry=registry,
        storage=storage,
        sources=sources,
        pool=pool,
        snapshots=snapshots,
        recordings=recordings,
        playback=playback,
        webrtc=webrtc,
    )
    return ServiceContext(
        cfg=cfg,
        bus=bus,
        registry=registry,
        storage=storage,
        sources=sources,
        pool=pool,
        snapshots=snapshots,
        recordings=recordings,
        playback=playback,
        webrtc=webrtc,
        service=service,
    )
