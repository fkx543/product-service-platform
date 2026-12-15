# 使用与部署手册

适用设备：LubanCat RK3588 / Debian 11  
适用版本：最小 RTSP 视频控制台（2026-11-24）

本手册面向现场部署和使用人员。系统安装细节、Python 3.11 安装和更多底层排障见
[`DEPLOY_LUBANCAT_DEBIAN11.md`](DEPLOY_LUBANCAT_DEBIAN11.md)。

---

## 1. 系统功能

系统在板子上接收一路 RTSP 视频，并在浏览器中提供：

- WebRTC 实时画面；
- 截屏 JPG；
- 连续录制单个 MP4；
- 截屏/录像完成后浏览器自动下载；
- 设备本地保留媒体副本。

摄像头可以通过两种方式接入：

```text
push：摄像头主动推流到板子 MediaMTX
pull：MediaMTX 主动拉取摄像头 RTSP
```

两种方式最终都发布到：

```text
rtsp://127.0.0.1:8554/cam
```

页面没有登录、角色权限和 RTSP 地址编辑入口，只适合可信局域网。

---

## 2. 默认参数

| 项目 | 默认值 |
| --- | --- |
| 板子地址 | `192.168.20.105` |
| Web 页面 | `http://192.168.20.105:18080` |
| 项目目录 | `/opt/product_service_platform` |
| 服务用户 | `psp` |
| MediaMTX | `127.0.0.1:8554` |
| 默认 RTSP | `rtsp://127.0.0.1:8554/cam` |
| 媒体目录 | `/opt/product_service_platform/storage/media` |
| 主配置 | `config/app_config.json` |

> **不要执行 `sudo apt full-upgrade -y`。**  
> LubanCat 使用厂商 BSP，升级内核或 vendor 组件可能导致无法启动或摄像头异常。

---

## 3. 部署前准备

需要确认：

- 板子已安装 Debian 11，并能通过 `wlan0` 访问局域网；
- 能使用 SSH 登录板子；
- 摄像头 IP、RTSP 地址和账号密码；
- 摄像头支持 RTSP 推流或拉流；
- 板子已安装 FFmpeg、aiortc 和项目依赖；
- 板子时间正确，避免录像时间戳混乱。

先检查网络：

```bash
ip addr show wlan0
ip route
ping -c 3 192.168.20.1
```

---

## 4. 首次部署

### 4.1 复制项目

在开发机执行：

```bash
scp -r product_service_platform cat@192.168.20.105:/tmp/
```

在板子上执行：

```bash
sudo mkdir -p /opt/product_service_platform
sudo rsync -a /tmp/product_service_platform/ /opt/product_service_platform/
sudo chown -R psp:psp /opt/product_service_platform
```

不要复制开发机的 `.venv/`、`storage/` 或带真实凭据的 `config/camera_feed.json`。

### 4.2 Python 环境

板子上需要 Python 3.10+，当前部署使用 Python 3.11。创建虚拟环境并安装依赖：

```bash
cd /opt/product_service_platform
sudo -u psp python3.11 -m venv .venv
sudo -u psp /opt/product_service_platform/.venv/bin/python -m pip install \
  --prefer-binary \
  -r requirements.txt
```

检查：

```bash
sudo -u psp /opt/product_service_platform/.venv/bin/python -c \
  "import aiohttp, pydantic, cv2, aiortc; print('deps ok')"
```

如果 Python 3.11 尚未安装，按详细部署手册第 6 节操作。

### 4.3 主配置

编辑：

```text
/opt/product_service_platform/config/app_config.json
```

至少确认：

```json
{
  "server": {
    "host": "0.0.0.0",
    "port": 18080,
    "open_browser": false
  },
  "rtsp": {
    "transport": "tcp",
    "default_rtsp_url": "rtsp://127.0.0.1:8554/cam"
  },
  "network": {
    "webrtc_interface": "wlan0"
  }
}
```

`webrtc_interface` 必须填实际联网网卡，当前是 `wlan0`。

### 4.4 安装 MediaMTX

MediaMTX 放在：

```text
/opt/mediamtx/mediamtx
/opt/mediamtx/mediamtx.yml
```

默认只监听 `127.0.0.1:8554`。摄像头 `push` 模式会通过生成配置改为 `0.0.0.0:8554`，并启用发布认证。

### 4.5 安装 systemd 服务

```bash
cd /opt/product_service_platform
sudo cp scripts/embedded/product-service.service /etc/systemd/system/
sudo cp scripts/embedded/mediamtx.service /etc/systemd/system/
sudo cp scripts/embedded/image-slideshow.service /etc/systemd/system/
sudo cp scripts/embedded/avahi-product-service.service \
  /etc/avahi/services/product-service.service
sudo systemctl daemon-reload
```

可选服务：`psp-firewall.service` 仅在内核支持 nftables 时安装。LubanCat 当前可能不支持，按详细手册处理。

---

## 5. 接入摄像头

### 5.1 选择模式

| 摄像头能力 | 使用模式 |
| --- | --- |
| 支持主动 RTSP 推流 | `push` |
| 只提供 RTSP 拉流地址 | `pull` |

同一时间只能有一个发布源占用 `/cam`。使用摄像头时必须停止图片轮播：

```bash
sudo systemctl disable --now image-slideshow
```

### 5.2 创建配置

```bash
cd /opt/product_service_platform
sudo -u psp cp config/camera_feed.example.json config/camera_feed.json
sudo -u psp nano config/camera_feed.json
```

`config/camera_feed.json` 含摄像头凭据，不要提交到 Git。

### 5.3 push 模式

配置示例：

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

`allow_ips` 填摄像头 IP。摄像头不支持认证时，可设置：

```json
"allow_anonymous": true
```

但必须同时配置 `allow_ips`，否则生成器会拒绝。

### 5.4 pull 模式

配置示例：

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

如果摄像头地址本身已包含凭据，可把 `username` 和 `password` 留空。

### 5.5 生成 MediaMTX 配置

```bash
cd /opt/product_service_platform
sudo /opt/product_service_platform/.venv/bin/python \
  -m product_service.camera_feed \
  --config /opt/product_service_platform/config/camera_feed.json \
  --output /opt/mediamtx/mediamtx.yml
```

检查配置：

```bash
/opt/mediamtx/mediamtx --validate-conf /opt/mediamtx/mediamtx.yml
```

生成器会保留一个 `mediamtx.yml.bak`。

### 5.6 重启并检查

```bash
sudo systemctl restart mediamtx product-service

ffprobe -rtsp_transport tcp \
  -select_streams v:0 \
  -show_entries stream=codec_name,width,height,avg_frame_rate \
  -of default=noprint_wrappers=1 \
  rtsp://127.0.0.1:8554/cam
```

输出包含 `codec_name=h264` 才说明 `/cam` 有视频。

---

## 6. 启动、停止和检查

### 图片轮播测试方案

```bash
sudo systemctl start mediamtx
sudo systemctl start image-slideshow
sudo systemctl start product-service
sudo systemctl start avahi-daemon
```

### 摄像头方案

```bash
sudo systemctl start mediamtx
sudo systemctl start product-service
sudo systemctl start avahi-daemon
```

### 状态检查

```bash
systemctl is-active mediamtx image-slideshow product-service avahi-daemon
curl -fsS http://127.0.0.1:18080/api/health
ss -lntup | grep -E '18080|8554'
```

停止：

```bash
sudo systemctl stop product-service mediamtx
```

---

## 7. 浏览器使用

打开：

```text
http://192.168.20.105:18080
```

页面操作：

1. 等待 WebRTC 画面出现；
2. 点击“截屏”生成 JPG，浏览器自动下载；
3. 点击“开始录屏”开始连续录制；
4. 点击“停止录屏”结束，浏览器自动下载单个 MP4；
5. 设备端保留副本在：

```text
/opt/product_service_platform/storage/media
```

更新前端后按 `Ctrl+F5` 强制刷新。

---

## 8. 更新系统

### 在线更新

Windows 更新服务运行在 `8000` 端口时：

```bash
cd /tmp
curl --noproxy '*' -fL -O http://192.168.20.60:8000/psp-board-update.sh
sudo bash psp-board-update.sh http://192.168.20.60:8000
```

脚本会：

- 下载 `psp-runtime-update.tar.gz`；
- 校验 SHA256；
- 备份 `product_service/` 和 `web/`；
- 更新并重启；
- 健康检查失败时自动回滚；
- 健康检查成功后清理旧账户/运行时设置残留。

### 离线更新

把 `psp-runtime-update.tar.gz` 和校验文件拷到板子，手动更新：

```bash
sudo systemctl stop product-service
sudo tar -xzf /tmp/psp-runtime-update.tar.gz -C /opt/product_service_platform
sudo chown -R psp:psp /opt/product_service_platform/product_service \
  /opt/product_service_platform/web
sudo systemctl start product-service
```

更新包不会覆盖：

```text
config/app_config.json
config/camera_feed.json
storage/
```

---

## 9. 常见故障

| 现象 | 优先检查 |
| --- | --- |
| 页面打不开 | `systemctl status product-service`；`ss -lntp | grep 18080`；防火墙 |
| 页面能开但没有画面 | `ffprobe rtsp://127.0.0.1:8554/cam`；摄像头是否在推流 |
| `/cam` 返回 404 | 没有发布源，或 push/pull 配置未生效 |
| push 返回 401 | 摄像头发布的用户名/密码错误，或 IP 不在 `allow_ips` |
| pull 拉不到流 | 摄像头 RTSP 地址、账号、网络是否可达 |
| WebRTC 黑屏但 ffprobe 正常 | 编码不是 H.264，或 `webrtc_interface` 配错 |
| 截屏失败 | 源没有出帧，或摄像头断流 |
| 录屏没有文件 | `ffmpeg` 是否安装，磁盘是否已满 |
| 更新后页面仍旧 | 按 `Ctrl+F5`，或检查服务是否启动 |
| 图片轮播和摄像头冲突 | 停用 `image-slideshow`，`/cam` 只能有一个发布源 |

日志：

```bash
sudo journalctl -u product-service -f
sudo journalctl -u mediamtx -f
sudo journalctl -u image-slideshow -f
```

---

## 10. 安全与维护

- 应用没有登录和权限控制，只应部署在可信局域网；
- 不要把 `18080` 或 `push` 模式的 `8554` 直接暴露到公网；
- `push` 模式必须使用发布密码和摄像头 IP 限制；
- 摄像头凭据只保存在 `config/camera_feed.json`；
- 定期备份 `config/`，按需备份 `storage/media`；
- 不要执行 `sudo apt full-upgrade -y`；
- 更换摄像头或网络后，重新检查 `/cam`。

---

## 11. 文件位置

```text
/opt/product_service_platform/
├─ product_service/        后端
├─ web/                    前端
├─ config/app_config.json  主配置
├─ config/camera_feed.json 摄像头接入配置（不提交）
├─ storage/media/          截屏和录像
├─ storage/service.db      文件/录制记录
├─ storage/logs/           应用日志
└─ storage/rtsp_sources.json RTSP 地址覆盖
```

相关文档：

- [完整部署手册](DEPLOY_LUBANCAT_DEBIAN11.md)
- [项目总览](PROJECT_OVERVIEW.md)
- [图片轮播推流](SLIDESHOW.md)
- [验收记录](VERIFICATION.md)
