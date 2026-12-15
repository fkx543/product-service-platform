# 设备端 systemd 与网络脚本

本目录包含产品服务、MediaMTX、图片轮播推流、mDNS 和可选 nftables 的部署文件。LubanCat RK3588 Debian 11 的主部署手册：
[`../../docs/DEPLOY_LUBANCAT_DEBIAN11.md`](../../docs/DEPLOY_LUBANCAT_DEBIAN11.md)。

## 文件

| 文件 | 作用 |
| --- | --- |
| `product-service.service` | 启动产品服务，监听 `0.0.0.0:18080` |
| `mediamtx.service` | 启动 MediaMTX；默认本机，摄像头推流模式按生成的配置监听 `0.0.0.0:8554` |
| `image-slideshow.service` | 图片轮播并推流至 MediaMTX `/cam` |
| `avahi-product-service.service` | mDNS 发布 HTTP 服务 |
| `setup-ubuntu.sh` | Ubuntu 22.04/24.04 安装辅助脚本；LubanCat 按主部署手册操作 |
| `psp-firewall.nft`、`psp-firewall.service` | 可选 nftables 规则及加载服务 |

## 服务启动

图片轮播方案：

```bash
sudo systemctl start mediamtx
sudo systemctl start image-slideshow
sudo systemctl start product-service
sudo systemctl start avahi-daemon
```

摄像头方案应停止 `image-slideshow`，再按以下方式选择推流或拉流。同一时间只允许一个发布源占用 `/cam`。

## 摄像头接流

复制示例并编辑：

```bash
cd /opt/product_service_platform
sudo -u psp cp config/camera_feed.example.json config/camera_feed.json
sudo -u psp nano config/camera_feed.json
```

`mode: push` 表示摄像头主动推到板子；`mode: pull` 表示 MediaMTX 主动拉摄像头。
生成配置：

```bash
sudo /opt/product_service_platform/.venv/bin/python \
  -m product_service.camera_feed \
  --config /opt/product_service_platform/config/camera_feed.json \
  --output /opt/mediamtx/mediamtx.yml
```

生成后重启 `mediamtx` 和 `product-service`。`push` 模式必须配置发布密码和摄像头 IP；`pull` 模式只监听本机 RTSP 端口。

## 端口与检查

- `18080/tcp`：Web 控制台、REST、WebSocket 和 WebRTC 信令。
- `8554/tcp`：默认本机回环；只有 `push` 模式才对摄像头网络开放，需配合认证和 IP 限制。
- WebRTC 媒体使用 UDP；如启用防火墙，需按现场网络配置放行。

```bash
systemctl is-active mediamtx product-service
curl -fsS http://127.0.0.1:18080/api/health
ss -lntup | grep -E '18080|8554'
```

浏览器访问 `http://<设备IP>:18080`。截屏和录屏由页面触发并自动下载，设备端保留媒体副本。当前应用无登录和权限控制，只应部署在可信局域网。
