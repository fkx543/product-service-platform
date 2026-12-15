"""最小设备端视频产品服务。

当前只保留 RTSP 拉流、WebRTC 预览、截屏、连续录屏和媒体下载：

    ProductServicePort   -> service.py
    RtspClientPool       -> rtsp_pool.py
    SnapshotService      -> snapshot.py
    VideoRecorder        -> recorder.py
    PlaybackService      -> playback.py
    MediaStorageManager  -> storage.py
    RestApi              -> api.py
    WebSocketHub         -> ws.py
"""

# 包版本号，供 --version 与启动横幅使用
__version__ = "1.0.0"
# 对外导出的符号，仅暴露版本号
__all__ = ["__version__"]
