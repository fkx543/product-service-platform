# 设备端视频控制台（最小版）

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Release](https://img.shields.io/github/v/release/fkx543/product-service-platform?style=flat-square)](https://github.com/fkx543/product-service-platform/releases)
[![CI](https://github.com/fkx543/product-service-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/fkx543/product-service-platform/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![aiohttp](https://img.shields.io/badge/aiohttp-3.9%2B-2C5BB4?style=flat-square)
![WebRTC](https://img.shields.io/badge/WebRTC-aiortc-0A66C2?style=flat-square)
![RK3588](https://img.shields.io/badge/Platform-RK3588-0B5FFF?style=flat-square)

> LubanCat RK3588 设备端 RTSP 视频控制台：WebRTC 实时预览、JPG 截屏、连续 MP4 录制，支持摄像头 push / pull 接入。

### 界面预览

| 实时画面 | 录制中 | 截屏 |
| --- | --- | --- |
| ![实时画面](docs/screenshots/02-dev-screen.png) | ![录制中](docs/screenshots/02b-dev-recording.png) | ![截屏](docs/screenshots/03-snapshot.png) |

当前版本只保留：

- RTSP 拉流
- WebRTC 实时画面
- 截屏 JPG
- 连续录屏单个 MP4
- 截屏/录屏自动下载
- 服务端 RTSP 地址配置

已删除：

- 登录、会话、Cookie、CSRF、密码和角色权限
- 设置、文件管理、工程调试
- 任务查询/取消、raw_usb、硬件命令
- 日志、诊断、审计接口
- 目录选择器、运行时设置
- 前端 RTSP 地址输入面板

---

## 1. 启动

### 图片轮播版

```bash
sudo systemctl start mediamtx
sudo systemctl stop rtsp-camera-pusher 2>/dev/null || true
sudo systemctl reset-failed image-slideshow 2>/dev/null || true
sudo systemctl start image-slideshow
sudo systemctl start product-service
sudo systemctl start avahi-daemon
```

检查：

```bash
systemctl is-active mediamtx image-slideshow product-service avahi-daemon

ffprobe -rtsp_transport tcp \
  -select_streams v:0 \
  -show_entries stream=codec_name,width,height,avg_frame_rate \
  -of default=noprint_wrappers=1 \
  rtsp://127.0.0.1:8554/cam
```

### 摄像头方案

按 2.1 配置摄像头 `push` 或 `pull` 后：

```bash
sudo systemctl stop image-slideshow 2>/dev/null || true
sudo systemctl start mediamtx
sudo systemctl start product-service
sudo systemctl start avahi-daemon
```

不要再同时启动图片轮播或其他推流器，`/cam` 只能有一个发布源。

浏览器：

```text
http://192.168.20.105:18080
```

按 `Ctrl+F5`。

---

## 2. RTSP 地址

页面不再显示地址输入框。运行时地址优先读：

```text
storage/rtsp_sources.json
```

示例：

```json
{
  "rtsp:cam": "rtsp://127.0.0.1:8554/cam"
}
```

没有该文件时使用：

```text
config/app_config.json -> sources[rtsp:cam].url
```

修改后：

```bash
sudo systemctl restart product-service
```

### 2.1 摄像头推流 / 拉流

摄像头有两种接入方式，最终都发布到本机：

```text
rtsp://127.0.0.1:8554/cam
```

| 模式 | 数据方向 | 适用 |
| --- | --- | --- |
| `push` | 摄像头主动推流到板子 MediaMTX | 摄像头支持 RTSP 发布 |
| `pull` | MediaMTX 主动拉取摄像头 RTSP | 摄像头只提供 RTSP 地址 |

复制示例配置：

```bash
cd /opt/product_service_platform
sudo -u psp cp config/camera_feed.example.json config/camera_feed.json
sudo -u psp nano config/camera_feed.json
```

`push` 示例：

```json
{
  "mode": "push",
  "push": {
    "username": "camera",
    "password": "换成强密码",
    "allow_ips": ["192.168.20.50"],
    "allow_anonymous": false
  }
}
```

摄像头推流地址：

```text
rtsp://camera:换成强密码@192.168.20.105:8554/cam
```

`pull` 示例：

```json
{
  "mode": "pull",
  "pull": {
    "url": "rtsp://192.168.20.50:554/stream1",
    "username": "admin",
    "password": "摄像头密码",
    "transport": "tcp"
  }
}
```

生成 MediaMTX 配置并重启：

```bash
sudo /opt/product_service_platform/.venv/bin/python \
  -m product_service.camera_feed \
  --config /opt/product_service_platform/config/camera_feed.json \
  --output /opt/mediamtx/mediamtx.yml

# 切换为摄像头后，停止图片轮播，避免同时发布 /cam
sudo systemctl disable --now image-slideshow

sudo systemctl restart mediamtx product-service
```

检查：

```bash
ffprobe -rtsp_transport tcp \
  -select_streams v:0 \
  -show_entries stream=codec_name,width,height,avg_frame_rate \
  -of default=noprint_wrappers=1 \
  rtsp://127.0.0.1:8554/cam
```

`push` 模式会监听 `0.0.0.0:8554`，必须使用发布用户名/密码和来源 IP 限制，不要直接把 RTSP 暴露到公网。`pull` 模式只监听 `127.0.0.1:8554`。

---

## 3. 当前 HTTP API

```text
GET  /api/health
GET  /api/bootstrap
POST /api/sources/open
POST /api/sources/{source_id}/webrtc/offer
DELETE /api/webrtc/{session_id}
POST /api/snapshots
POST /api/recordings
POST /api/recordings/stop
GET  /api/media/{file_id}/content
GET  /api/ws
GET  /                      前端页面
```

---

## 4. 文件结构

```text
product_service_platform/
├─ product_service/          后端
│  ├─ api.py                最小 HTTP API
│  ├─ service.py            视频/截屏/录屏编排
│  ├─ camera_feed.py        生成摄像头推流/拉流 MediaMTX 配置
│  ├─ rtsp_pool.py          RTSP 采集池
│  ├─ frame_sources.py      RTSP/摄像头抓帧
│  ├─ snapshot.py           JPG/PNG/BMP 截屏
│  ├─ recorder.py           连续 MP4 录屏
│  ├─ webrtc.py             WebRTC 预览
│  ├─ playback.py           HTTP Range 下载
│  ├─ storage.py            媒体登记与配额
│  ├─ db.py                 SQLite 文件/录制记录
│  ├─ events.py             事件总线
│  ├─ ws.py                 WebSocket 推送
│  ├─ network.py            网卡/WebRTC 地址
│  └─ config.py             配置加载
├─ web/                      前端
│  ├─ index.html
│  ├─ css/app.css
│  └─ js/                    9 个 ES Module
├─ config/app_config.json    主配置
├─ config/camera_feed.example.json 摄像头接入示例
├─ scripts/embedded/         systemd 单元
├─ tools/                    推流与前端验收工具
├─ tests/                    最小测试集
└─ docs/                     部署与运维文档
```

---

## 5. 验证状态

```text
pytest: 27 passed
ruff: All checks passed
前端语法检查: 9 个文件通过
e2e_ui_probe.mjs: 11 通过 / 0 失败
```

E2E 覆盖：

- 视频播放
- 无 RTSP 地址面板
- 截屏 JPG 自动下载
- 录屏启动/停止
- MP4 自动下载
- 设置/文件/任务入口不存在

---

## 6. 资源优化

- 移除 0.5 秒周期的设备总览和完整遥测
- 数据源状态只在 ONLINE、断流、重连等状态跳变时推送
- 不再周期计算磁盘、全量遥测和审计统计
- 前端 CSS 从约 66 KB 缩减到约 20 KB
- 后端删除鉴权、任务、设置、日志、诊断、文件管理、raw_usb、硬件命令等模块

---

## 7. 部署与使用文档

- [使用与部署手册](docs/USER_DEPLOY_MANUAL.md)
- [使用与部署手册 HTML](docs/USER_DEPLOY_MANUAL.html)
- [LubanCat RK3588 Debian 11 部署手册](docs/DEPLOY_LUBANCAT_DEBIAN11.md)
- [LubanCat 部署 HTML](docs/DEPLOY_LUBANCAT_DEBIAN11.html)
- [项目总体说明](docs/PROJECT_OVERVIEW.md)
- [验收记录](docs/VERIFICATION.md)

---

## 8. 已知边界

- 当前只支持单路 RTSP 源。
- 页面不显示、也不接受 RTSP 地址修改；改地址需编辑服务端配置。
- 截屏/录屏固定保存到 `storage/media`。
- 录屏为单个连续 MP4，停止后由浏览器自动下载。
- 未安装 `aiortc` 时无法显示 WebRTC 画面。
- 未安装 `ffmpeg` 时无法录屏。
- 默认开放访问，仅适合可信局域网。