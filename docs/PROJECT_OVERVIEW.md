# 项目总览

## 项目目标

LubanCat RK3588 上的局域网 RTSP 视频控制台。浏览器观看实时画面、截屏或开始/停止录屏；媒体保存在设备并自动下载到浏览器。

仅支持单路 RTSP。地址由服务端配置，页面不提供编辑入口。应用没有登录和权限控制，只应部署在可信局域网。

## 数据流

```text
摄像头 ──推流（push）──┐
                      ├─ MediaMTX 127.0.0.1:8554/cam → RtspClientPool
摄像头 ──拉流（pull）──┘                                  ├─ WebRTC → 浏览器预览
                                                          ├─ SnapshotService → JPG
                                                          └─ VideoRecorder/FFmpeg → 单个 MP4
                                                                                          ↓
                                                              storage/media + SQLite 登记
                                                                                          ↓
                                                                            HTTP 下载到浏览器
```

摄像头支持主动 RTSP 推流时使用 `push`；只提供 RTSP 地址时使用 `pull`，由 MediaMTX 主动拉取。两种模式都最终发布到本机 `/cam`，产品服务不区分接入方式。

事件总线和 WebSocket 推送源/录制状态。SQLite 保存文件登记和录制会话，支持媒体寻址、用量统计及异常重启后的录像恢复。

## 核心文件

| 文件 | 职责 |
| --- | --- |
| `product_service/api.py`、`app.py` | HTTP/WebSocket 路由、应用装配与生命周期 |
| `product_service/config.py` | 主配置和环境变量加载 |
| `product_service/camera_feed.py` | 生成 MediaMTX 摄像头推流/拉流配置 |
| `product_service/frame_sources.py`、`rtsp_pool.py` | RTSP 源配置、采集、复用和重连 |
| `product_service/webrtc.py` | WebRTC 实时预览 |
| `product_service/snapshot.py`、`recorder.py` | 截屏与 FFmpeg 连续 MP4 录制 |
| `product_service/storage.py`、`db.py`、`playback.py` | 媒体保存、SQLite 登记和 HTTP 下载 |
| `product_service/events.py`、`ws.py` | 实时状态事件 |
| `web/` | 视频画面、截屏/录屏操作和浏览器下载 |
| `tools/image_slideshow_pusher.py` | 图片轮播推流到 MediaMTX `/cam` |

## API

```text
GET    /api/health
GET    /api/bootstrap
POST   /api/sources/open
POST   /api/sources/{source_id}/webrtc/offer
DELETE /api/webrtc/{session_id}
POST   /api/snapshots
POST   /api/recordings
POST   /api/recordings/stop
GET    /api/media/{file_id}/content
GET    /api/ws
GET    /                     前端页面
```

未知 `/api/*` 路径返回 JSON 404。保留统一错误格式、请求 ID、请求体大小限制和基础安全响应头；没有登录、权限、CORS 或幂等缓存。

## 配置和数据

- 主配置：`config/app_config.json`
- 摄像头接入：`config/camera_feed.json`（示例 `config/camera_feed.example.json`）
- RTSP 覆盖：`storage/rtsp_sources.json`，优先于主配置
- 默认 RTSP：`rtsp://127.0.0.1:8554/cam`
- 媒体：`storage/media/`
- SQLite：`storage/service.db`
- 日志：`storage/logs/`

摄像头 `push`/`pull` 配置由 `product_service.camera_feed` 生成 MediaMTX YAML，命令见 README 2.1 和部署手册 11.7。

更新包仅覆盖 `product_service/`、`web/` 和摄像头示例配置，不包含板端 `config/camera_feed.json`、`config/app_config.json`、`storage/`。更新时不要删除媒体、数据库、日志或 RTSP 覆盖文件。

## LubanCat 运行参数

| 项目 | 值 |
| --- | --- |
| 系统/目录/用户 | Debian 11 / `/opt/product_service_platform` / `psp` |
| Web | `0.0.0.0:18080` |
| MediaMTX | `127.0.0.1:8554` |
| 媒体目录 | `/opt/product_service_platform/storage/media` |
| 页面 | `http://192.168.20.105:18080` |

图片轮播方案启动：

```bash
sudo systemctl start mediamtx image-slideshow product-service avahi-daemon
```

摄像头方案用摄像头推流服务替代 `image-slideshow`。同一时间只能有一个推流器发布 `/cam`。部署步骤见 [`DEPLOY_LUBANCAT_DEBIAN11.md`](DEPLOY_LUBANCAT_DEBIAN11.md)。不要运行 `sudo apt full-upgrade -y`。

## 验证

```bash
python -m ruff check product_service tests tools
python -m pytest -q
node tools/check_js.mjs
node tools/e2e_ui_probe.mjs --base http://127.0.0.1:18080 --out docs/screenshots
```

最近本机验收：pytest 27 passed、ruff 通过、9 个 JS 文件通过、E2E 11 通过 / 0 失败。板端更新后仍需现场复验。

## 边界

- 截屏/录屏固定保存到 `storage/media`；录制为单个连续 MP4。
- 没有推流器向 `/cam` 发布时，页面没有画面。
- WebRTC 预览需要 `aiortc`；录屏需要 `ffmpeg`。
