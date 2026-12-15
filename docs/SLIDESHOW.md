# Ubuntu 图片轮播推流（替代摄像头）

目标：

```text
图片目录 → FFmpeg 循环编码 → MediaMTX rtsp://127.0.0.1:8554/cam
→ 产品服务 rtsp:cam → 浏览器 WebRTC 预览/录制
```

产品服务的数据源配置不需要改，仍然是：

```json
{
  "id": "rtsp:cam",
  "url": "rtsp://127.0.0.1:8554/cam"
}
```

> 图片轮播和摄像头接入互斥：`/cam` 同一时间只能有一个发布源。
> 使用摄像头时请停止 `image-slideshow`，并参考
> [`DEPLOY_LUBANCAT_DEBIAN11.md`](DEPLOY_LUBANCAT_DEBIAN11.md) 的 11.7 节配置推流或拉流。

---

## 1. Ubuntu 安装依赖

适用 Ubuntu 22.04/24.04：

```bash
sudo apt update
sudo apt install -y \
  python3 python3-venv ffmpeg \
  avahi-daemon avahi-utils nftables
```

检查：

```bash
ffmpeg -version
python3 --version
avahi-daemon --version
```

---

## 2. 部署项目

```bash
sudo mkdir -p /opt/product_service_platform
# 把项目文件复制到该目录，例如 rsync / scp / git clone
cd /opt/product_service_platform

python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

目录结构应包含：

```text
/opt/product_service_platform/
├── product_service/
├── web/
├── tools/image_slideshow_pusher.py
├── config/app_config.json
└── .venv/
```

---

## 3. 部署 MediaMTX

```bash
sudo mkdir -p /opt/mediamtx
# 将 MediaMTX Linux amd64 解压到 /opt/mediamtx
sudo chown -R psp:psp /opt/mediamtx
```

`mediamtx.yml` 关键配置：

```yaml
rtspAddress: 127.0.0.1:8554
```

只监听回环，观看电脑不直接访问 8554。

---

## 4. 产品服务配置

`config/app_config.json`：

```json
{
  "server": {
    "host": "0.0.0.0",
    "port": 18080
  },
  "network": {
    "hostname": "",
    "discovery": true,
    "discovery_port": 37020,
    "webrtc_interface": "eth0"
  },
  "device": {
    "default_source": "rtsp:cam"
  },
  "sources": [
    {
      "id": "rtsp:cam",
      "label": "图片轮播",
      "kind": "rtsp",
      "url": "rtsp://127.0.0.1:8554/cam",
      "width": 1280,
      "height": 720,
      "fps": 25,
      "dev_only": false
    }
  ]
}
```

`webrtc_interface` 用实际有线网卡名：

```bash
ip route show default
# default ... dev eth0
```

---

## 5. 准备图片

```bash
sudo mkdir -p /var/lib/psp/slides
sudo chown -R psp:psp /var/lib/psp/slides
```

把图片复制进去：

```text
/var/lib/psp/slides/
├── 01-欢迎.jpg
├── 02-流程.png
└── 03-注意事项.jpg
```

支持：

```text
.jpg .jpeg .png .bmp .webp
```

脚本按文件名自然排序，建议：

```text
01-xxx.jpg
02-xxx.jpg
10-xxx.jpg
```

推荐所有图片使用相同比例，避免出现黑边过大。

---

## 6. 手动验证推流

```bash
cd /opt/product_service_platform
.venv/bin/python tools/image_slideshow_pusher.py \
  --images /var/lib/psp/slides \
  --rtsp-url rtsp://127.0.0.1:8554/cam \
  --width 1280 --height 720 \
  --fps 25 --duration 5 --bitrate 4M
```

参数：

| 参数 | 说明 |
|---|---|
| `--duration` | 每张图片显示秒数 |
| `--fps` | 输出帧率 |
| `--width/--height` | 输出分辨率 |
| `--bitrate` | H.264 码率 |
| `--transport` | RTSP 传输，默认 TCP |
| `--watch` | 检测图片变化并自动重启，默认 5 秒；0 关闭 |
| `--run-seconds` | 临时运行秒数，0 表示永久 |

另开终端验证：

```bash
ffprobe -v error -rtsp_transport tcp \
  -show_entries stream=codec_name,width,height,r_frame_rate \
  -of default=noprint_wrappers=1 \
  rtsp://127.0.0.1:8554/cam
```

期望：

```text
codec_name=h264
width=1280
height=720
r_frame_rate=25/1
```

浏览器打开产品服务：

```text
http://<设备IP>:18080
```

数据源选择 `rtsp:cam`，应能看到图片轮播画面。

---

## 7. systemd 常驻

安装服务：

```bash
sudo APP_DIR=/opt/product_service_platform \
     IFACE=eth0 \
     DEVICE_HOSTNAME=psp-a1b2c3 \
     ./scripts/embedded/setup-ubuntu.sh
```

`setup-ubuntu.sh` 会安装：

```text
/etc/systemd/system/image-slideshow.service
```

默认不启用。需要图片轮播时：

```bash
sudo systemctl enable --now image-slideshow.service
sudo systemctl status image-slideshow.service
journalctl -u image-slideshow.service -f
```

服务默认参数：

```text
/var/lib/psp/slides
rtsp://127.0.0.1:8554/cam
1280x720 @ 25fps
每张 5 秒
4M 码率
```

如果需要修改，编辑：

```bash
sudo systemctl edit --full image-slideshow.service
```

---

## 8. 摄像头和图片轮播切换

使用图片轮播：

```bash
sudo systemctl stop camera-pusher.service 2>/dev/null || true
sudo systemctl disable camera-pusher.service 2>/dev/null || true
sudo systemctl enable --now image-slideshow.service
```

切回摄像头：

```bash
sudo systemctl stop image-slideshow.service
sudo systemctl disable image-slideshow.service
sudo systemctl enable --now camera-pusher.service
```

两者不能同时推同一个 RTSP 路径 `cam`，否则会互相抢占。

---

## 9. 低配设备调参

如果 CPU 占用过高：

```bash
--width 640 --height 480 --fps 15 --bitrate 1M --preset veryfast
```

如果画面模糊：

```bash
--width 1280 --height 720 --fps 25 --bitrate 4M
```

静态图片本身码率需求不高，`2M–4M` 通常足够。

---

## 10. 常见问题

| 现象 | 检查 |
|---|---|
| 启动后立即退出 | 图片目录为空/格式不支持；看 `journalctl -u image-slideshow` |
| 产品服务源一直离线 | MediaMTX 是否运行；`rtsp://127.0.0.1:8554/cam` 是否可 ffprobe |
| 画面黑屏/比例不对 | 图片损坏或宽高比差异过大；检查 `--width/--height` |
| 图片更新后不生效 | 脚本默认 5 秒检测一次；或重启服务 |
| CPU 100% | 降低分辨率/帧率/码率，或改用 `--preset ultrafast` |
| Windows 打不开页面 | 用 `python tools\find_device.py` 查当前 IP；检查防火墙 18080 |
| WebRTC 黑屏 | 检查 `network.webrtc_interface` 是否为实际有线网卡；放行 UDP |

---

## 11. 观看端

使用 Windows 浏览器发现并打开控制台：

```powershell
python tools\find_device.py --open
```

也可以直接访问设备地址：

```text
http://<设备IP>:18080
```

截屏和录屏由浏览器操作，完成后自动下载到浏览器默认下载目录；设备端仍保留副本。部署细节见
[`DEPLOY_LUBANCAT_DEBIAN11.md`](DEPLOY_LUBANCAT_DEBIAN11.md)。
