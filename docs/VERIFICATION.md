# 验收记录

- 最新验收：2026-11-24（增加摄像头推流/拉流接入）
- 环境：Windows 11 / Python 3.13.9 / aiohttp 3.13.2 / OpenCV / NumPy / Pillow / FFmpeg
- 浏览器：Google Chrome headless + CDP
- RTSP：MediaMTX 1.21.3 + FFmpeg 测试图推流

---

## 1. 结果汇总

| 验收项 | 命令 | 结果 |
| --- | --- | --- |
| 单元 + 集成测试 | `python -m pytest` | **27 passed** |
| 后端静态检查 | `python -m ruff check product_service tests tools` | **All checks passed** |
| 前端语法检查 | `node tools/check_js.mjs` | **9 个文件全部通过** |
| 浏览器界面验收 | `node tools/e2e_ui_probe.mjs` | **11 通过 / 0 失败** |
| 无登录访问 | 浏览器打开首页 | 通过：直接进入画面 |
| 视频显示 | WebRTC + MediaMTX | 通过：1280×720@25，H.264 |
| 截屏 | 点击“截屏” | 通过：JPG 自动下载，板子保留一份 |
| 录屏 | 点击“开始/停止录屏” | 通过：单个 MP4 自动下载，板子保留一份 |
| RTSP 地址面板 | 浏览器 DOM | 通过：已移除，页面自动连接服务端地址 |
| 已移除入口 | 浏览器 DOM | 通过：无登录页、设置、文件、任务、调试入口 |
| 最小后端 | 代码/路由 | 通过：仅保留 23 条路由；登录、权限、任务、设置、文件、日志、诊断、审计、raw_usb、硬件命令已删除 |
| 前端资源 | 文件大小 | JS 13→9 个；CSS 约 66 KB→19 KB |
| 后端降耗 | 遥测 | 移除 0.5s 周期广播，数据源状态改为跳变时推送 |
| 摄像头推流 | MediaMTX push + 认证 | 通过：生成配置有效，带凭据推流可被本机 `/cam` 读取，无凭据发布返回 401 |
| 摄像头拉流 | MediaMTX pull | 通过：生成配置有效，MediaMTX 能从源 RTSP 拉取并转发到本机 `/cam` |

E2E 截图：

- `docs/screenshots/02-dev-screen.png`
- `docs/screenshots/02b-dev-recording.png`
- `docs/screenshots/03-snapshot.png`

---

## 2. pytest 覆盖

`tests/test_units.py`：

- 截屏/录制请求模型默认值与非法 `source_id` 拒绝；
- Range 解析：普通区间、后缀区间、越界、多段与非法单位；
- 文件名路径穿越防护；
- RTSP 地址运行时覆盖持久化到 `storage/rtsp_sources.json`；
- 存储路径穿越清洗与配额拒绝；
- RTSP 推流命令中 FFmpeg 可执行文件只出现一次。

`tests/test_api.py`：

- `/api/health`、首页资源版本与 `/api/bootstrap`；
- 截屏 JPEG/PNG/BMP 文件头与媒体宽高；
- 连续录制输出单个 MP4、停止后 Range 206 下载与 `download=1`；
- 遗留 `rec_*.mp4` 孤儿文件恢复为 `INCOMPLETE`；
- WebRTC offer/answer 建立后收到一帧 320×240 视频；
- WebSocket 无需登录即可收到 hello；
- 已删除的 `/api/files`、`/api/tasks`、`/api/settings`、`/api/logs`、`/api/auth/me`、`/api/raw-usb` 全部返回 404。

`tests/test_camera_feed.py`：

- `push` 模式生成 `source: publisher`、发布认证和摄像头 IP 限制；
- `pull` 模式生成摄像头 URL、凭据编码、`sourceOnDemand` 和 TCP 传输；
- 匿名发布未配置 IP 白名单时拒绝；
- 拉流模式缺少 RTSP 地址时拒绝；
- 覆盖 MediaMTX 配置时生成 `.bak` 备份。

---

## 3. 前端 E2E 覆盖

`tools/e2e_ui_probe.mjs`：

- 顶部只保留“画面”模式；
- 视频正常播放；
- 无登录页直接进入画面；
- 截屏按钮存在；
- 录屏按钮存在；
- RTSP 地址面板已移除；
- 设置/任务/文件功能已移除；
- 截屏 JPG 自动下载；
- 录屏启动；
- 录屏停止；
- 录屏 MP4 自动下载。

---

## 4. 启动方式

```bash
sudo systemctl start mediamtx
sudo systemctl start image-slideshow   # 或 rtsp-camera-pusher
sudo systemctl start product-service
sudo systemctl start avahi-daemon
```

浏览器打开：

```text
http://192.168.20.105:18080
```

---

## 5. 已知边界

- 当前只支持单路 RTSP 源。
- 页面不显示也不接受 RTSP 地址修改；改地址需编辑服务端配置并重启。
- 截屏/录屏固定保存到 `storage/media`。
- 录屏为单个连续 MP4，停止后由浏览器自动下载。
- 未安装 `aiortc` 时无法显示 WebRTC 画面。
- 未安装 `ffmpeg` 时无法录屏。
- 默认开放访问，仅适合可信局域网。
- 本记录是本地 Windows 环境验收；板端需要按部署手册更新后复验。
