# LubanCat RK3588（Debian 11）部署操作手册（最新版）

> **文档状态：唯一维护入口。**
> 后续所有部署命令、路径、版本变化都直接更新本文，并在文末“变更记录”追加一行。
> 旧的聊天记录、旧版部署文档不再作为操作依据。

| 项目 | 当前值 |
| --- | --- |
| 开发板 | LubanCat / RK3588 |
| 系统 | Debian 11（bullseye） |
| 业务网卡 | `wlan0` |
| 板子 IP | `192.168.20.105/24` |
| 网关 | `192.168.20.1` |
| 项目目录 | `/opt/product_service_platform` |
| 服务用户 | `psp` |
| Web 端口 | `18080` |
| MediaMTX | `/opt/mediamtx`，仅监听 `127.0.0.1:8554` |
| 最后更新 | 2026-11-23 |

## 部署拓扑

```text
Windows 浏览器
  │  http://192.168.20.105:18080
  ▼
product-service（板子，0.0.0.0:18080）
  │  拉流 rtsp://127.0.0.1:8554/cam
  ▼
MediaMTX（板子，127.0.0.1:8554）
  ▲
  │  推流
摄像头 / USB 摄像头 / 图片轮播 / IP 摄像头
```

数据流：

```text
摄像头或图片
  → 推流端编码 H.264
  → MediaMTX /cam
  → product-service 的 RtspClientPool 解码
  → WebRTC 预览 / 截屏 / 录屏
  → storage/media
  → 浏览器自动下载到 Windows
```

### 当前界面（2026-11-23）

- **没有登录页**：打开 `http://192.168.20.105:18080` 直接进入画面。
- 登录、会话、Cookie/CSRF、角色权限、任务、设置、文件管理、日志、诊断、审计、
  raw_usb、硬件命令和目录选择器已从后端代码删除。
- 顶部只有“画面”；页面自动连接服务端配置的 RTSP 地址，不再显示地址输入框。
- RTSP 地址优先读取 `storage/rtsp_sources.json`，没有该文件时读取 `config/app_config.json`。
- 中间是 WebRTC 实时画面；右侧只有“截屏”和“开始录屏/停止录屏”。
- 截屏保存 JPG，录屏保存单个 MP4；完成后浏览器自动下载，板子保留一份。

> **重要：不要执行 `sudo apt full-upgrade -y`。**
> LubanCat 是 vendor BSP 镜像，包含 Rockchip 内核、U-Boot、xserver 等定制包。
> `full-upgrade` 可能升级内核相关包或 vendor 组件，导致板子无法启动、摄像头或显示异常。
> 本文只安装应用需要的软件包。

---

## 0. 当前进度

截至 2026-11-23：

- [x] 修复 Debian 11 apt 源
- [x] 时间同步
- [x] 确认 `wlan0` 网络
- [x] 安装系统依赖
- [x] 创建 `psp` 用户并复制项目
- [x] 安装 Python 3.11
- [x] 创建 `.venv` 并安装运行依赖
- [x] 安装 MediaMTX
- [x] 修改 `config/app_config.json`
- [x] 安装 systemd / mDNS
- [x] 启动 `mediamtx`、`product-service`、`avahi-daemon`
- [ ] 配置 RTSP 视频源（按 11.7 选择摄像头 push 或 pull）
- [ ] 验证 `/cam` 能持续输出视频
- [ ] 浏览器验收 WebRTC / 截屏下载 / 录屏下载
- [ ] 浏览器验收修改 RTSP 地址后重新连接
- [ ] 推流改为开机自启
- [x] 删除登录、会话、角色权限、任务、设置、文件、日志、诊断等后端模块

> `psp-firewall` 因内核不支持 nftables 暂时跳过，这是预期行为；设备只部署在可信局域网。

### 0.1 最短部署路径

| 步骤 | 内容 |
| --- | --- |
| 1 | 修复 apt 源、时间同步、确认 `wlan0` |
| 2 | 安装系统依赖 |
| 3 | 安装 Python 3.11、创建 `.venv`、安装依赖 |
| 4 | 创建 `psp` 用户并复制项目到 `/opt/product_service_platform` |
| 5 | 安装 MediaMTX（`linux_arm64` 包） |
| 6 | 修改 `config/app_config.json`（`webrtc_interface=wlan0`） |
| 7 | 运行 `setup-ubuntu.sh` |
| 8 | 启动 `mediamtx`、`product-service`、`avahi-daemon` |
| 9 | 启动摄像头或测试图推流到 `rtsp://127.0.0.1:8554/cam` |
| 10 | 浏览器访问 `http://192.168.20.105:18080`，截屏/录屏自动下载 |
| 11 | 配置推流开机自启 |

> 第 1～6 节是系统准备，正常不需要重做；第 7 节开始是服务部署和验收。

---

## 1. 修复 Debian 11 的 apt 源

Debian 11 已结束常规安全支持，USTC 的 `bullseye-security` 镜像已经不完整。
本文使用 `archive.debian.org`，让旧系统还能安装软件，但这**不等于仍有安全更新**。
设备应部署在可信局域网，后续尽量迁移到 Debian 12 或 Ubuntu 22.04。

### 1.1 备份当前源

```bash
sudo cp /etc/apt/sources.list /etc/apt/sources.list.bak
cat /etc/apt/sources.list
ls /etc/apt/sources.list.d/
```

保留 `cloud.embedfire.com` 的 vendor 源，只替换 Debian 官方源。

### 1.2 修改 sources.list

```bash
sudo nano /etc/apt/sources.list
```

把原来的 USTC Debian 源注释掉，加入：

```text
deb https://archive.debian.org/debian bullseye main contrib non-free
deb https://archive.debian.org/debian-security bullseye-security main contrib non-free
```

如果 HTTPS 很慢，可以换成 HTTP：

```text
deb http://archive.debian.org/debian bullseye main contrib non-free
deb http://archive.debian.org/debian-security bullseye-security main contrib non-free
```

如果 `/etc/apt/sources.list.d/` 里也有 `mirrors.ustc.edu.cn/debian`，同样注释掉。

### 1.3 关闭过期 Release 校验

```bash
sudo tee /etc/apt/apt.conf.d/99archive >/dev/null <<'EOF'
Acquire::Check-Valid-Until "false";
EOF

sudo apt update
```

更新时 vendor 源有警告可以暂时忽略，重点是 Debian 源不再大量 404。

---

## 2. 时间同步

```bash
sudo apt install -y systemd-timesyncd
sudo systemctl enable --now systemd-timesyncd
sudo timedatectl set-ntp true
timedatectl status
```

如果仍然提示 `NTP not supported`，改用 chrony：

```bash
sudo apt install -y chrony
sudo systemctl enable --now chrony
chronyc tracking
```

时间不准会导致录像时间戳、日志和文件列表错乱。

---

## 3. 确认网络接口

查看默认路由和地址：

```bash
ip route
ip -4 addr show
```

当前环境：

```text
default via 192.168.20.1 dev wlan0
wlan0  UP  192.168.20.105/24
eth0   DOWN
```

因此本文统一使用：

```text
IFACE=wlan0
```

Wi-Fi 建议关闭省电，减少 WebRTC 卡顿：

```bash
sudo iw dev wlan0 set power_save off
```

如果以后接网线并启用 `eth0`，再把 `IFACE` 和 `network.webrtc_interface` 改成 `eth0`。
视频部署优先建议有线网络。

---

## 4. 安装系统依赖

```bash
sudo apt install -y \
  build-essential pkg-config git curl wget rsync ca-certificates \
  ffmpeg v4l-utils \
  avahi-daemon avahi-utils nftables \
  libgl1-mesa-glx libglib2.0-0 libsm6 libxext6 \
  libssl-dev libffi-dev libsrtp2-dev \
  libavformat-dev libavcodec-dev libavdevice-dev \
  libavutil-dev libswscale-dev libswresample-dev \
  libavfilter-dev \
  libx264-dev libvpx-dev libopus-dev \
  zlib1g-dev libncurses5-dev libgdbm-dev libnss3-dev \
  libreadline-dev libsqlite3-dev libbz2-dev liblzma-dev \
  uuid-dev tk-dev
```

说明：

- `ffmpeg`：录制、RTSP 推流、`ffprobe` 验证
- `v4l-utils`：检查 USB / MIPI 摄像头
- `avahi`：mDNS 设备发现
- `nftables`：防火墙
- `libav*`、`libx264`、`libvpx`、`libsrtp2`：aiortc / PyAV 编译依赖
- `libgl1-mesa-glx` 等：OpenCV 兼容库

如果 `libgl1-mesa-glx` 不存在，尝试：

```bash
sudo apt install -y libgl1 libglib2.0-0 libsm6 libxext6
```

验证：

```bash
ffmpeg -version | head -n 1
ffprobe -version | head -n 1
v4l2-ctl --version
```

---

## 5. 创建 psp 用户并部署项目

> 当前板子已完成本节；重建或换板时按本节执行。

```bash
sudo useradd --system --create-home --shell /usr/sbin/nologin psp 2>/dev/null || true
sudo usermod -aG video psp
```

`psp` 加入 `video` 组后才能访问 `/dev/video0`。

复制项目到 `/opt`。如果板子没有 `rsync`：

```bash
sudo apt install -y rsync
```

从开发机上传：

```bash
scp -r product_service_platform cat@192.168.20.105:/tmp/
```

> 不要复制开发机的 `.venv/`、`storage/` 或开发机专用的 `config/app_config.json`。
> 虚拟环境需在板子上重新创建；保留板端自己的主配置、RTSP 覆盖文件和媒体数据。

板子上：

```bash
sudo mkdir -p /opt/product_service_platform
sudo rsync -a /tmp/product_service_platform/ /opt/product_service_platform/
sudo chown -R psp:psp /opt/product_service_platform
```

没有 `rsync` 时用 `cp -a`：

```bash
sudo mkdir -p /opt/product_service_platform
sudo cp -a /tmp/product_service_platform/. /opt/product_service_platform/
sudo chown -R psp:psp /opt/product_service_platform
```

检查：

```bash
id psp
ls -ld /opt/product_service_platform
ls -l /opt/product_service_platform/requirements.txt
```

---

## 6. Python 3.11、虚拟环境与依赖

Debian 11 默认是 Python 3.9，项目要求 Python 3.10+。
**不要覆盖系统 Python**，也不要删除 `/usr/bin/python3`。

> 当前板子已经完成 Python 3.11 和 `.venv` 创建，日常部署只需验证，不要重复安装。

### 6.1 验证当前 Python

```bash
cd /opt/product_service_platform

readlink -f .venv/bin/python
.venv/bin/python -V
.venv/bin/pip -V
.venv/bin/python -c "import ssl; print(ssl.OPENSSL_VERSION)"
```

预期：

```text
/opt/python3.11/bin/python3.11
# 或
/opt/uv-python/cpython-3.11.../bin/python3.11

Python 3.11.x
pip ... from ... (python 3.11)
OpenSSL ...
```

如果 `readlink` 指向 `/usr/bin/python3.9`，说明虚拟环境建错了，需要按 6.2 重建。

### 6.2 如果需要重建 Python 3.11

推荐使用预编译 Python，避免在 RK3588 上源码编译。

#### 方案 A：uv 预编译（推荐）

```bash
# 安装 uv 到 /usr/local/bin
curl -LsSf https://astral.sh/uv/install.sh | \
  sudo env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh

# 把 Python 3.11 安装到 /opt/uv-python
sudo env UV_PYTHON_INSTALL_DIR=/opt/uv-python uv python install 3.11

# 找到实际解释器路径
PY311=$(ls -d /opt/uv-python/cpython-3.11.*/bin/python3.11 | head -n1)
echo "$PY311"
"$PY311" -V
```

#### 方案 B：Miniforge 预编译

```bash
cd /tmp
wget https://github.com/conda-forge/miniforge/releases/latest/download/Miniforge3-Linux-aarch64.sh
sudo bash Miniforge3-Linux-aarch64.sh -b -p /opt/miniforge3

sudo /opt/miniforge3/bin/conda create -y -p /opt/python3.11 python=3.11
/opt/python3.11/bin/python3.11 -V
```

#### 方案 C：源码编译（不推荐，耗时长）

只有预编译方案都不可用时才使用：

```bash
sudo apt install -y libssl-dev zlib1g-dev libncurses5-dev \
  libgdbm-dev libnss3-dev libreadline-dev libsqlite3-dev \
  libbz2-dev liblzma-dev uuid-dev tk-dev

cd /tmp
wget https://www.python.org/ftp/python/3.11.9/Python-3.11.9.tgz
tar -xf Python-3.11.9.tgz
cd Python-3.11.9

./configure --prefix=/opt/python3.11 --with-ensurepip=install
make -j4
sudo make altinstall
/opt/python3.11/bin/python3.11 -V
```

RK3588 内存较小时使用 `make -j2`。

### 6.3 创建虚拟环境

```bash
sudo -u psp /opt/python3.11/bin/python3.11 -m venv \
  /opt/product_service_platform/.venv

sudo -u psp /opt/product_service_platform/.venv/bin/python -m pip install -U \
  pip setuptools wheel
```

如果使用 uv 的路径，把 `/opt/python3.11/bin/python3.11` 换成 `$PY311` 的实际路径。

### 6.4 安装运行依赖

RK3588 使用 headless OpenCV，避免安装桌面 GUI 依赖：

```bash
cd /opt/product_service_platform

sed 's/^opencv-python.*/opencv-python-headless>=4.8/' requirements.txt | \
  sudo -u psp tee requirements-rk3588.txt >/dev/null
```

> 注意：`/opt/product_service_platform` 属于 `psp`，直接执行
> `sed ... > requirements-rk3588.txt` 会提示“权限不够”。
> 必须用 `sudo -u psp tee`，或者用 `sudo -u psp nano` 创建文件。

安装：

```bash
sudo -u psp /opt/product_service_platform/.venv/bin/python -m pip install \
  --prefer-binary \
  --timeout 120 \
  --retries 20 \
  -i https://pypi.tuna.tsinghua.edu.cn/simple \
  -r /opt/product_service_platform/requirements-rk3588.txt
```

如果清华源不稳定，换阿里云：

```bash
sudo -u psp /opt/product_service_platform/.venv/bin/python -m pip install \
  --prefer-binary --timeout 120 --retries 20 \
  -i https://mirrors.aliyun.com/pypi/simple/ \
  -r /opt/product_service_platform/requirements-rk3588.txt
```

### 6.5 检查依赖是否完整

```bash
sudo -u psp /opt/product_service_platform/.venv/bin/python - <<'PY'
import sys
print("Python:", sys.version)

for name in ("aiohttp", "pydantic", "numpy", "cv2", "PIL", "aiortc", "ifaddr"):
    try:
        mod = __import__(name)
        print(f"OK   {name:8} {getattr(mod, '__version__', '?')}")
    except Exception as exc:
        print(f"FAIL {name:8} {exc}")
PY

sudo -u psp /opt/product_service_platform/.venv/bin/pip check
```

> `ifaddr` 显示 `?` 是正常的：它没有 `__version__` 属性，只要前面是 `OK` 就说明导入成功。
> 确认版本用 `pip show ifaddr`。

如果缺少某个包：

```bash
sudo -u psp /opt/product_service_platform/.venv/bin/python -m pip install \
  -i https://pypi.tuna.tsinghua.edu.cn/simple \
  aiohttp pydantic ifaddr
```

### 6.6 pip 太慢或下载中断时的离线方案

在 Windows 开发机预下载 aarch64 wheel：

```powershell
mkdir C:\psp_wheels

python -m pip download `
  --only-binary=:all: `
  --platform manylinux2014_aarch64 `
  --python-version 311 `
  --implementation cp `
  --abi cp311 `
  -d C:\psp_wheels `
  aiohttp pydantic numpy opencv-python-headless pillow aiortc ifaddr
```

把目录传到板子，例如在 Windows 上开 HTTP 服务：

```powershell
cd C:\psp_wheels
python -m http.server 8000 --bind 0.0.0.0
```

板子上：

```bash
mkdir -p /tmp/psp_wheels
cd /tmp/psp_wheels
wget -r -np -nH --cut-dirs=1 http://192.168.20.xxx:8000/
```

然后离线安装：

```bash
sudo -u psp /opt/product_service_platform/.venv/bin/python -m pip install \
  --no-index \
  --find-links=/tmp/psp_wheels \
  -r /opt/product_service_platform/requirements-rk3588.txt
```

---

## 7. 安装 MediaMTX ARM64

> **版本注意：MediaMTX v1.21.4 的 ARM64 包名是 `linux_arm64.tar.gz`，不是旧文档里的 `linux_arm64v8.tar.gz`。**
> 用错包名会得到 404，`mediamtx.tar.gz` 为空，后面就没有 `mediamtx.yml`。

### 7.1 下载

```bash
cd /tmp

MEDIAMTX_VERSION=v1.21.4
curl -fL --retry 5 --retry-delay 2 -o mediamtx.tar.gz \
  "https://github.com/bluenviron/mediamtx/releases/download/${MEDIAMTX_VERSION}/mediamtx_${MEDIAMTX_VERSION}_linux_arm64.tar.gz"

ls -lh mediamtx.tar.gz
tar -tzf mediamtx.tar.gz | head
```

正常情况下文件约 **30 MB**，`tar -tzf` 应看到：

```text
mediamtx
mediamtx.yml
LICENSE
```

如果 `ls -lh` 显示 0 字节或几 KB，说明下载失败，不要继续解压。

如果新版本又改了包名，先列出当前版本的资产名：

```bash
curl -fsSL https://api.github.com/repos/bluenviron/mediamtx/releases/latest \
  | grep browser_download_url
```

### 7.2 解压

```bash
sudo mkdir -p /opt/mediamtx
sudo tar -xzf /tmp/mediamtx.tar.gz -C /opt/mediamtx
sudo chown -R psp:psp /opt/mediamtx
sudo chmod +x /opt/mediamtx/mediamtx

ls -l /opt/mediamtx
```

应看到：

```text
mediamtx
mediamtx.yml
```

### 7.3 配置只监听本机

```bash
sudo sed -i 's/^rtspAddress:.*/rtspAddress: 127.0.0.1:8554/' /opt/mediamtx/mediamtx.yml
grep -n '^rtspAddress' /opt/mediamtx/mediamtx.yml
```

预期：

```text
rtspAddress: 127.0.0.1:8554
```

如果文件里没有 `rtspAddress` 行：

```bash
grep -q '^rtspAddress:' /opt/mediamtx/mediamtx.yml || \
  echo 'rtspAddress: 127.0.0.1:8554' | sudo tee -a /opt/mediamtx/mediamtx.yml
```

> 不要改成 `0.0.0.0:8554`，否则 RTSP 会直接暴露到局域网。

### 7.4 前台试运行

```bash
sudo -u psp /opt/mediamtx/mediamtx /opt/mediamtx/mediamtx.yml
```

另开终端检查：

```bash
sudo ss -lntp | grep 8554
```

应看到 `127.0.0.1:8554`。确认无误后按 `Ctrl+C` 停止，后面交给 systemd。

---

## 8. 修改产品服务配置

先备份：

```bash
sudo -u psp cp /opt/product_service_platform/config/app_config.json \
  /opt/product_service_platform/config/app_config.json.bak
```

用 Python 修改，避免手改 JSON 出错：

```bash
sudo -u psp /opt/product_service_platform/.venv/bin/python - <<'PY'
import json
import os

path = "/opt/product_service_platform/config/app_config.json"

with open(path, "r", encoding="utf-8") as handle:
    data = json.load(handle)

data["server"]["host"] = "0.0.0.0"
data["server"]["port"] = 18080
data["server"]["open_browser"] = False

data["rtsp"]["transport"] = "tcp"
data["rtsp"]["default_rtsp_url"] = "rtsp://127.0.0.1:8554/cam"

data["network"]["discovery"] = True
data["network"]["discovery_port"] = 37020
data["network"]["webrtc_interface"] = "wlan0"

tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as handle:
    json.dump(data, handle, ensure_ascii=False, indent=2)
    handle.write("\n")
os.replace(tmp, path)

print("config updated")
PY
```

检查：

```bash
grep -nE '"host"|"port"|"open_browser"|"transport"|"default_rtsp_url"|"webrtc_interface"' \
  /opt/product_service_platform/config/app_config.json

sudo -u psp /opt/product_service_platform/.venv/bin/python -m json.tool \
  /opt/product_service_platform/config/app_config.json >/dev/null && echo "JSON OK"
```

关键项：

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
    "discovery": true,
    "discovery_port": 37020,
    "webrtc_interface": "wlan0"
  }
}
```

注意：

- `webrtc_interface` 必须是 `wlan0`；
- 不要填 `eth0`（当前 DOWN）；
- 不要填 `lo`、`docker0`、`veth*`；
- 如果用 IP 摄像头，把 `default_rtsp_url` 改成摄像头地址；
- 应用没有登录和权限校验，不要直接暴露到公网；跨网访问应通过 VPN 或带 HTTPS/访问控制的反向代理。

---

## 9. 安装 systemd、mDNS、防火墙

```bash
cd /opt/product_service_platform
sudo chmod +x scripts/embedded/setup-ubuntu.sh

sudo APP_DIR=/opt/product_service_platform \
     APP_USER=psp \
     IFACE=wlan0 \
     DEVICE_HOSTNAME=psp-rk3588 \
     ./scripts/embedded/setup-ubuntu.sh
```

脚本会：

- 安装 `avahi`、`nftables`、`python3-venv`；
- 创建 `psp` 用户（已存在则保持）；
- 写 `product-service.service`、`mediamtx.service`；
- 写 Avahi mDNS；
- 生成 nftables 规则；
- 把 `network.webrtc_interface` 写回应用配置；
- 启用 `avahi-daemon`、`psp-firewall`、`mediamtx`、`product-service`。

脚本名字虽然叫 `setup-ubuntu.sh`，但 Debian 11 使用 systemd/avahi/nftables，逻辑兼容。

> 如果 `[2/6] 主机名` 步骤报 `Could not set property: Access denied`，
> 见 14.12。最新脚本会自动回退到直接写 `/etc/hostname`，不会中断部署。
>
> 如果 `[4/6]` 报 `nftables ... Operation not supported`，见 14.13。
> 最新脚本会跳过防火墙并继续部署，不会中断。

---

## 10. 启动与检查

```bash
sudo systemctl daemon-reload

sudo systemctl enable --now avahi-daemon
sudo systemctl enable --now psp-firewall 2>/dev/null || true
sudo systemctl enable --now mediamtx
sudo systemctl enable --now product-service
```

检查状态：

```bash
systemctl is-active mediamtx product-service avahi-daemon
```

预期三个都是：

```text
active
```

如果内核支持 nftables：

```bash
systemctl is-active psp-firewall
```

预期：

```text
active
```

如果内核不支持 nftables，`psp-firewall` 会保持 inactive，这是预期行为，先只用在可信局域网。

检查端口：

```bash
sudo ss -lntup | grep -E ':18080|:8554'
```

预期：

```text
0.0.0.0:18080
127.0.0.1:8554
```

健康检查：

```bash
curl -fsS http://127.0.0.1:18080/api/health
```

如果产品服务起不来：

```bash
sudo journalctl -u product-service -n 100 --no-pager
```

常见原因：

- 缺少 `aiohttp` / `pydantic` / `ifaddr`
- `app_config.json` JSON 格式错误
- 18080 端口被占用
- `webrtc_interface` 写错
- `.venv` 指向 Python 3.9

---

## 11. 配置 RTSP 视频源

产品服务默认从：

```text
rtsp://127.0.0.1:8554/cam
```

拉流。必须先有推流端把画面推到 MediaMTX 的 `/cam`。

### 11.0 RTSP 推流和拉流的关系

产品服务始终从板子本机的 `rtsp://127.0.0.1:8554/cam` 拉流。把视频送进 MediaMTX 有两种方式：

```text
方式 A（push）：摄像头 ──推流──> MediaMTX /cam ──> product-service
方式 B（pull）：MediaMTX ──拉取──> 摄像头 /cam ──> product-service
```

两种方式不能同时向同一个 `/cam` 发布。图片轮播、USB 摄像头推流、IP 摄像头和外部 FFmpeg 也只能保留一个发布源。

| 模式 | MediaMTX 监听 | 摄像头要求 |
| --- | --- | --- |
| `push` | `0.0.0.0:8554`（需要认证） | 支持主动 RTSP 推送 |
| `pull` | `127.0.0.1:8554` | 提供可访问的 RTSP 地址 |

产品服务拉流地址始终为：

```text
rtsp://127.0.0.1:8554/cam
```

如果 `/cam` 没有发布源，会出现：

```text
method DESCRIBE failed: 404 Not Found
```

摄像头接入配置见 [11.7 摄像头 RTSP 推流 / 拉流](#117-摄像头-rtsp-推流--拉流)。

检查 MediaMTX 是否收到流：

```bash
ffprobe -rtsp_transport tcp \
  -select_streams v:0 \
  -show_entries stream=codec_name,width,height,avg_frame_rate \
  -of default=noprint_wrappers=1 \
  rtsp://127.0.0.1:8554/cam
```

能输出 `codec_name=h264` 才说明 `/cam` 有流。

### 11.1 USB UVC 摄像头

```bash
v4l2-ctl --list-devices
ls -l /dev/video*
v4l2-ctl -d /dev/video0 --list-formats-ext
```

确认支持的分辨率和帧率，例如：

```text
1280x720 30fps
640x480 30fps
```

先前台推流：

```bash
sudo -u psp /opt/product_service_platform/.venv/bin/python \
  /opt/product_service_platform/tools/rtsp_camera_pusher.py \
  --device /dev/video0 \
  --size 1280x720 \
  --fps 25
```

如果摄像头只支持 30fps，把 `--fps 25` 改成 `--fps 30`。

验证：

```bash
ffprobe -rtsp_transport tcp \
  -select_streams v:0 \
  -show_entries stream=codec_name,width,height,avg_frame_rate \
  -of default=noprint_wrappers=1 \
  rtsp://127.0.0.1:8554/cam
```

预期类似：

```text
codec_name=h264
width=1280
height=720
avg_frame_rate=25/1
```

如果摄像头本身输出就是黑的，先直接抓一帧确认：

```bash
ffmpeg -hide_banner -f v4l2 -i /dev/video0 -frames:v 1 /tmp/camera.jpg
```

查看 `/tmp/camera.jpg`。如果也是黑的，检查镜头盖、隐私开关、曝光或摄像头是否被其他程序占用。

### 11.2 IP 摄像头

最简单的直连方式是不经过 MediaMTX，产品服务直接拉摄像头地址：

```json
"default_rtsp_url": "rtsp://user:password@192.168.1.100:554/stream1"
```

如果希望保持本机 `/cam` 路径统一管理，或需要 MediaMTX 代理摄像头流，使用
[11.7 的 pull 模式](#117-摄像头-rtsp-推流--拉流)。

然后：

```bash
sudo systemctl restart product-service
```

验证：

```bash
ffprobe -rtsp_transport tcp \
  -select_streams v:0 \
  -show_entries stream=codec_name,width,height,avg_frame_rate \
  -of default=noprint_wrappers=1 \
  'rtsp://user:password@192.168.1.100:554/stream1'
```

### 11.3 图片轮播测试源

没有摄像头时，用图片轮播验证整条链路：

```bash
sudo mkdir -p /opt/images
# 把 jpg/png 图片复制到 /opt/images
sudo chown -R psp:psp /opt/images

sudo -u psp /opt/product_service_platform/.venv/bin/python \
  /opt/product_service_platform/tools/image_slideshow_pusher.py \
  --images /opt/images \
  --width 1280 \
  --height 720 \
  --fps 25
```

注意参数是 `--images`，不是旧文档里的 `--dir`。

### 11.4 MIPI CSI 摄像头

RK3588 的 MIPI 摄像头通常依赖 Rockchip 的 `rkcif` / `rkisp` / media controller 驱动，不一定直接暴露为标准 V4L2 摄像头。

建议：

1. `v4l2-ctl --list-devices` 确认是否有 `/dev/videoX`；
2. `ffmpeg -f v4l2 -i /dev/videoX` 测试；
3. 如果标准 V4L2 不可用，使用厂商 GStreamer/RKMPP 管线；
4. 首次部署优先用 USB 摄像头或 IP 摄像头验证整条链路。

### 11.5 推流做成 systemd 服务

摄像头验证通过后，再创建开机自启：

```bash
sudo tee /etc/systemd/system/rtsp-camera-pusher.service >/dev/null <<'EOF'
[Unit]
Description=RTSP camera pusher
After=mediamtx.service
Requires=mediamtx.service

[Service]
Type=simple
User=psp
Group=psp
WorkingDirectory=/opt/product_service_platform
ExecStart=/opt/product_service_platform/.venv/bin/python tools/rtsp_camera_pusher.py --device /dev/video0 --size 1280x720 --fps 25
Restart=always
RestartSec=3
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now rtsp-camera-pusher
```

查看日志：

```bash
sudo journalctl -u rtsp-camera-pusher -f
```

生产环境建议把 `/dev/video0` 换成稳定路径：

```bash
ls -l /dev/v4l/by-id/
```

例如：

```text
/dev/v4l/by-id/usb-xxxx-video-index0
```

避免重启后摄像头编号变化。

### 11.6 如何修改推流 / 拉流地址

先判断你要改的是哪一类：

| 目标 | 需要改哪里 |
| --- | --- |
| 只改产品服务拉流地址 | `storage/rtsp_sources.json`，或 `config/app_config.json` |
| 改 MediaMTX 里的推流路径 | 推流端 `--url` + 产品服务拉流地址 |
| USB 摄像头换成 IP 摄像头 | 停掉推流端，把产品服务地址改成摄像头 URL |
| 推流端从 Windows 改到板子 | 在板子上运行推流脚本 |
| 让 Windows 能推流到板子 | 修改 MediaMTX `rtspAddress`（不推荐暴露） |

#### 11.6.1 修改当前拉流地址

页面已移除 RTSP 地址面板。修改地址时，编辑运行时覆盖文件：

```bash
sudo -u psp nano /opt/product_service_platform/storage/rtsp_sources.json
```

内容示例：

```json
{
  "rtsp:cam": "rtsp://127.0.0.1:8554/cam"
}
```

或 IP 摄像头：

```json
{
  "rtsp:cam": "rtsp://user:password@192.168.1.100:554/stream1"
}
```

保存后重启：

```bash
sudo systemctl restart product-service
```

特点：

- 重启后生效；
- 该文件存在时优先级高于 `config/app_config.json`；
- 录制过程中不要重启服务，先停止录屏。

#### 11.6.2 修改默认配置中的拉流地址

配置文件：

```text
/opt/product_service_platform/config/app_config.json
```

重点两处：

```json
{
  "rtsp": {
    "default_rtsp_url": "rtsp://127.0.0.1:8554/cam",
    "transport": "tcp"
  },
  "sources": [
    {
      "id": "rtsp:cam",
      "url": "rtsp://127.0.0.1:8554/cam"
    }
  ]
}
```

优先级：

```text
storage/rtsp_sources.json 里的运行时覆盖
  > sources 里 rtsp:cam 的 url
    > rtsp.default_rtsp_url
```

如果 `storage/rtsp_sources.json` 存在，先删除它，否则会继续覆盖配置中的地址：

```bash
sudo rm -f /opt/product_service_platform/storage/rtsp_sources.json
```

建议两处写成同一个地址。修改脚本：

```bash
cd /opt/product_service_platform
sudo -u psp cp config/app_config.json config/app_config.json.bak
```

```bash
sudo -u psp /opt/product_service_platform/.venv/bin/python - <<'PY'
import json
import os

path = "/opt/product_service_platform/config/app_config.json"
new_url = "rtsp://192.168.1.100:554/stream1"

with open(path, "r", encoding="utf-8") as handle:
    data = json.load(handle)

data["rtsp"]["default_rtsp_url"] = new_url

for source in data.get("sources", []):
    if source.get("id") == "rtsp:cam":
        source["url"] = new_url

tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as handle:
    json.dump(data, handle, ensure_ascii=False, indent=2)
    handle.write("\n")
os.replace(tmp, path)

print("new url:", new_url)
PY
```

重启：

```bash
sudo systemctl restart product-service
```

#### 11.6.3 修改推流端地址

USB 摄像头推流脚本：

```bash
sudo -u psp /opt/product_service_platform/.venv/bin/python \
  /opt/product_service_platform/tools/rtsp_camera_pusher.py \
  --url rtsp://127.0.0.1:8554/cam \
  --device /dev/video0 \
  --size 1280x720 \
  --fps 25
```

图片轮播：

```bash
sudo -u psp /opt/product_service_platform/.venv/bin/python \
  /opt/product_service_platform/tools/image_slideshow_pusher.py \
  --rtsp-url rtsp://127.0.0.1:8554/live \
  --images /opt/images \
  --width 1280 \
  --height 720 \
  --fps 25
```

FFmpeg 测试图：

```bash
ffmpeg -hide_banner -loglevel warning -re \
  -f lavfi -i testsrc2=size=1280x720:rate=25 \
  -c:v libx264 -preset ultrafast -tune zerolatency \
  -g 25 -pix_fmt yuv420p \
  -f rtsp -rtsp_transport tcp \
  rtsp://127.0.0.1:8554/cam
```

如果推流路径从 `/cam` 改成 `/live`，产品服务拉流地址也必须改成：

```text
rtsp://127.0.0.1:8554/live
```

#### 11.6.4 修改 systemd 推流命令

如果使用 `rtsp-camera-pusher.service`：

```bash
sudo systemctl edit rtsp-camera-pusher
```

在打开的文件中写入：

```ini
[Service]
ExecStart=
ExecStart=/opt/product_service_platform/.venv/bin/python tools/rtsp_camera_pusher.py --url rtsp://127.0.0.1:8554/live --device /dev/video0 --size 1280x720 --fps 25
```

注意第一行空的 `ExecStart=` 用来清空原命令，不能省略。

然后：

```bash
sudo systemctl daemon-reload
sudo systemctl restart rtsp-camera-pusher
```

或者直接编辑 unit：

```bash
sudo systemctl cat rtsp-camera-pusher
sudo nano /etc/systemd/system/rtsp-camera-pusher.service
```

#### 11.6.5 让 Windows 推流到板子

MediaMTX 默认只监听：

```text
127.0.0.1:8554
```

Windows 推流端不能直接推。两个选择：

1. **推荐：把推流脚本放到板子上运行**，继续推 `127.0.0.1:8554`；
2. 临时修改 MediaMTX 监听所有网卡：

```bash
sudo sed -i 's/^rtspAddress:.*/rtspAddress: 0.0.0.0:8554/' \
  /opt/mediamtx/mediamtx.yml
sudo systemctl restart mediamtx
```

Windows 推流地址改成：

```text
rtsp://192.168.20.105:8554/cam
```

> 这会暂时把 RTSP 暴露到局域网，只建议在可信网络中使用。

如果板子内核不支持 nftables，RTSP 端口没有防火墙保护，更要避免使用 `0.0.0.0`。

#### 11.6.6 修改后验证

板子上：

```bash
ffprobe -rtsp_transport tcp \
  -select_streams v:0 \
  -show_entries stream=codec_name,width,height,avg_frame_rate \
  -of default=noprint_wrappers=1 \
  rtsp://127.0.0.1:8554/cam
```

预期：

```text
codec_name=h264
width=1280
height=720
avg_frame_rate=25/1
```

再看产品服务：

```bash
curl -fsS http://127.0.0.1:18080/api/health
sudo journalctl -u product-service -n 50 --no-pager
```

网页上点“打开 / 重连”，确认画面恢复。

#### 11.6.7 常见错误

| 现象 | 原因 |
| --- | --- |
| `404 Not Found` | 推流端没有推到该路径，或路径不一致 |
| `Connection refused` | MediaMTX 没启动，或地址/端口写错 |
| 能连接但黑屏 | 推流端没出帧，或摄像头被占用 |
| WebRTC 黑屏但 `ffprobe` 正常 | 编码不是 H.264，或 WebRTC 网络问题 |
| Windows 推流失败 | MediaMTX 只监听 `127.0.0.1`；如摄像头推流，按 11.7 切换到 `push` 模式 |
| 重启后地址恢复 | 检查 `storage/rtsp_sources.json` 或 `config/app_config.json` |
| 应用新地址失败 | 正在录制，或源被互斥组占用；先停止录制 |

### 11.7 摄像头 RTSP 推流 / 拉流

摄像头型号未定时，可以把两种接入方式都准备好，按现场能力选择一种。

#### 11.7.1 配置文件

复制示例：

```bash
cd /opt/product_service_platform
sudo -u psp cp config/camera_feed.example.json config/camera_feed.json
sudo -u psp nano config/camera_feed.json
```

`config/camera_feed.json` 含真实摄像头凭据，已加入 `.gitignore`，不要提交。

#### 11.7.2 摄像头主动推流（push）

适用于摄像头支持“RTSP 发布/推流”的情况。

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

`allow_ips` 填摄像头 IP；多台备用摄像头可写多个地址。若摄像头完全不支持 RTSP 认证，可设置 `allow_anonymous: true`，但必须同时配置 `allow_ips`，否则生成器会拒绝。

#### 11.7.3 MediaMTX 主动拉流（pull）

适用于摄像头只提供 RTSP 地址、不能主动推送的情况。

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

用户名/密码为空时，直接把凭据写在 `url` 里也可以。`transport` 建议先用 `tcp`。

#### 11.7.4 生成 MediaMTX 配置

```bash
cd /opt/product_service_platform
sudo /opt/product_service_platform/.venv/bin/python \
  -m product_service.camera_feed \
  --config /opt/product_service_platform/config/camera_feed.json \
  --output /opt/mediamtx/mediamtx.yml
```

生成前可检查 YAML：

```bash
sudo /opt/mediamtx/mediamtx --validate-conf /opt/mediamtx/mediamtx.yml
```

生成器会保留一个 `mediamtx.yml.bak`。`push` 模式监听 `0.0.0.0:8554` 并启用内部认证；`pull` 模式只监听 `127.0.0.1:8554`。

#### 11.7.5 切换和验证

```bash
# 摄像头接入时停止图片轮播，避免同时发布 /cam
sudo systemctl disable --now image-slideshow
sudo systemctl restart mediamtx product-service

ffprobe -rtsp_transport tcp \
  -select_streams v:0 \
  -show_entries stream=codec_name,width,height,avg_frame_rate \
  -of default=noprint_wrappers=1 \
  rtsp://127.0.0.1:8554/cam
```

预期输出包含 `codec_name=h264`。随后在浏览器打开 `http://192.168.20.105:18080`，确认 WebRTC、截屏和录屏。

#### 11.7.6 安全边界

- `push` 模式需要摄像头访问板子 `8554/tcp`；只允许摄像头 IP，不要向整个网络开放。
- `pull` 模式由板子主动连接摄像头，不开放 8554 给摄像头网络。
- 不要同时运行图片轮播、USB 摄像头推流和 IP 摄像头推流；`/cam` 只允许一个发布源。
- 摄像头凭据只放在 `config/camera_feed.json`，不要写进网页或提交到 Git。

---

## 12. 浏览器访问与验收

同一局域网 Windows 打开：

```text
http://192.168.20.105:18080
```

或：

```text
http://psp-rk3588.local:18080
```

Windows 不一定能解析 `.local`，优先用 IP。

当前默认 **没有登录页**，打开上方地址直接进入画面。

验收顺序：

1. 页面自动连接配置中的 RTSP 地址，画面左上角显示“在线”；
2. 主画面出现 WebRTC 实时视频；
3. 点“截屏”，Windows 浏览器自动下载 JPG；
4. 点“开始录屏”，按钮变为“停止录屏”，右侧计时开始；
5. 录 5～10 秒后点“停止录屏”，Windows 浏览器自动下载单个 MP4；
6. 页面不再显示 RTSP 地址输入框。

如需切换 RTSP 地址，按 11.6.1 修改 `storage/rtsp_sources.json` 后重启服务。

板子上确认文件：

```bash
ls -lh /opt/product_service_platform/storage/media | tail -n 10
```

API 健康检查：

```bash
curl -fsS http://127.0.0.1:18080/api/health
```

如果 WebRTC 状态是在线但画面黑屏，先确认推流本身有画面：

```bash
ffmpeg -hide_banner -loglevel error \
  -rtsp_transport tcp -i rtsp://127.0.0.1:8554/cam \
  -frames:v 1 -y /tmp/rtsp_frame.jpg
```

查看 `/tmp/rtsp_frame.jpg`。如果也是黑的，问题在摄像头或推流端，不在 WebRTC。

如果推流正常、WebRTC 仍黑屏，可以尝试把配置里的：

```json
"webrtc_codec": "h264"
```

改成：

```json
"webrtc_codec": "vp8"
```

然后：

```bash
sudo systemctl restart product-service
```

### 12.1 文件位置与自动下载

页面不再提供“保存到”目录选择，所有新文件固定写入：

```text
/opt/product_service_platform/storage/media
```

文件类型：

```text
snap_*.jpg                             截屏（JPG）
rec_*.mp4                              连续录屏（单个文件）
```

相关路径：

```text
/opt/product_service_platform/storage/service.db      SQLite 文件登记
/opt/product_service_platform/storage/logs/service.log 应用日志
/opt/product_service_platform/storage/rtsp_sources.json RTSP 地址覆盖（可选）
```

录制停止后，浏览器会自动把单个 MP4 下载到 Windows 的：

```text
C:\Users\<用户名>\Downloads
```

板子上的文件仍然保留在 `storage/media`，但当前界面不提供文件管理入口。

### 12.2 从 Windows 传文件到板子

推荐两种方式。

#### 方式 A：SCP（推荐）

板子开启 SSH：

```bash
sudo apt install -y openssh-server
sudo systemctl enable --now ssh
sudo ss -lntp | grep ':22'
```

Windows PowerShell：

```powershell
scp "C:\本地路径\文件.tar.gz" cat@192.168.20.105:/tmp/
```

如果 Windows 没有 `scp`，安装“OpenSSH 客户端”，或使用 WinSCP / FileZilla。

#### 方式 B：HTTP

Windows 上进入文件所在目录：

```powershell
cd "C:\firmware"
python -m http.server 8000 --bind 0.0.0.0
```

先确认 Windows 当前实际 IP：

```powershell
ipconfig
```

板子上下载：

```bash
cd /tmp
wget -O 文件.tar.gz http://<Windows实际IP>:8000/文件.tar.gz
```

如果报“没有找到主机的路由”，说明 Windows IP 变了或 WLAN 已断开；以 `ipconfig` 中实际连接的网卡为准。
如果 ping 通但下载失败，在 Windows 管理员 PowerShell 放行端口：

```powershell
New-NetFirewallRule -DisplayName "PSP HTTP 8000" `
  -Direction Inbound -Protocol TCP -LocalPort 8000 -Action Allow
```

#### 方式 C：U 盘

```bash
lsblk -f
sudo mkdir -p /mnt/usb
sudo mount /dev/sda1 /mnt/usb
cp /mnt/usb/文件.tar.gz /tmp/
sudo umount /mnt/usb
```

---

## 13. 安全与日常维护

### 13.1 访问控制

当前代码已经没有登录页、账户、会话和角色权限模块，也没有 `auth` 配置项。
控制台适合部署在可信局域网，不能直接暴露到公网。

如需公网访问，应在反向代理层增加 HTTPS 和访问控制，例如 Basic Auth、VPN 或
仅允许固定 IP。不要依赖应用内权限。

确认服务只监听预期网卡：

```bash
ss -lntp | grep 18080
```

旧版 `/opt/product_service_platform/config/users.json` 已不再使用，可删除。


### 13.2 时间与时区

```bash
sudo timedatectl set-timezone Asia/Shanghai
sudo timedatectl set-ntp true
timedatectl status
```

### 13.3 备份配置

```bash
sudo tar -czf /root/psp-config-$(date +%F).tar.gz \
  -C /opt/product_service_platform config
```

`storage/` 里是媒体文件，是否备份按现场需求决定。

### 13.4 查看日志

```bash
sudo journalctl -u product-service -f
sudo journalctl -u mediamtx -f
sudo journalctl -u rtsp-camera-pusher -f
```

### 13.5 升级应用

```bash
sudo systemctl stop product-service

sudo tar -czf /root/psp-before-upgrade-$(date +%F-%H%M).tar.gz \
  -C /opt/product_service_platform config

# 复制新代码到 /opt/product_service_platform
# 保留板端 config/app_config.json、config/camera_feed.json 和 storage/；更新代码时不要用开发机配置覆盖

sudo chown -R psp:psp /opt/product_service_platform
sudo -u psp /opt/product_service_platform/.venv/bin/python -m pip install \
  -r /opt/product_service_platform/requirements-rk3588.txt

sudo systemctl start product-service
```

### 13.6 重启与停止服务

查看当前有哪些服务单元：

```bash
systemctl list-unit-files --type=service \
  | grep -E 'product-service|mediamtx|rtsp-camera-pusher|image-slideshow|psp-firewall'
```

标准重启顺序：先 MediaMTX，再产品服务，最后推流端。

```bash
sudo systemctl daemon-reload

sudo systemctl restart mediamtx
sudo systemctl restart product-service
sudo systemctl restart avahi-daemon

# 有摄像头推流服务时
sudo systemctl restart rtsp-camera-pusher 2>/dev/null || true
```

如果使用图片轮播，把 `rtsp-camera-pusher` 换成：

```bash
sudo systemctl restart image-slideshow 2>/dev/null || true
```

> `rtsp-camera-pusher` 和 `image-slideshow` 都会向 `/cam` 推流，
> 同一时间只能运行一个。

检查状态：

```bash
systemctl is-active mediamtx product-service avahi-daemon
systemctl is-active psp-firewall 2>/dev/null || true

sudo ss -lntup | grep -E ':18080|:8554'
curl -fsS http://127.0.0.1:18080/api/health
```

`psp-firewall` 在 nftables 不受支持时是 `inactive`，这是预期行为。

手动推流脚本重启（没有 systemd 单元时）：

```bash
sudo pkill -f rtsp_camera_pusher.py 2>/dev/null || true

sudo -u psp bash -c '
  nohup /opt/product_service_platform/.venv/bin/python \
    /opt/product_service_platform/tools/rtsp_camera_pusher.py \
    --device /dev/video0 --size 1280x720 --fps 25 \
    >/tmp/rtsp-pusher.log 2>&1 &
'

tail -f /tmp/rtsp-pusher.log
```

测试图源重启：

```bash
sudo pkill -f 'testsrc2' 2>/dev/null || true

sudo -u psp bash -c '
  nohup ffmpeg -hide_banner -loglevel warning -re \
    -f lavfi -i testsrc2=size=1280x720:rate=25 \
    -c:v libx264 -preset ultrafast -tune zerolatency \
    -g 25 -pix_fmt yuv420p \
    -f rtsp -rtsp_transport tcp \
    rtsp://127.0.0.1:8554/cam \
    >/tmp/testpattern.log 2>&1 &
'

tail -f /tmp/testpattern.log
```

全部停止：

```bash
sudo systemctl stop rtsp-camera-pusher 2>/dev/null || true
sudo systemctl stop image-slideshow 2>/dev/null || true
sudo systemctl stop product-service
sudo systemctl stop mediamtx
```

不需要停止 `avahi-daemon`，除非要改主机名或排查 mDNS。

---

## 14. 故障排查

### 14.1 `apt update` 大量 404

检查 `/etc/apt/sources.list` 是否已经改成 `archive.debian.org`，并确认：

```bash
cat /etc/apt/apt.conf.d/99archive
```

应包含：

```text
Acquire::Check-Valid-Until "false";
```

### 14.2 写文件提示“权限不够”

`/opt/product_service_platform` 属于 `psp`，当前登录用户是 `cat`。

不要这样写：

```bash
sed ... > requirements-rk3588.txt
```

改用：

```bash
sed ... | sudo -u psp tee requirements-rk3588.txt >/dev/null
```

或者：

```bash
sudo -u psp nano requirements-rk3588.txt
```

### 14.3 `pip` 报 `from versions: none`

通常不是包不存在，而是 pip 没有访问到索引。

```bash
sudo -u psp /opt/product_service_platform/.venv/bin/pip config list
sudo -u psp /opt/product_service_platform/.venv/bin/python -c "import ssl; print(ssl.OPENSSL_VERSION)"
curl -4 -I https://pypi.org/simple/aiohttp/
curl -4 -I https://pypi.tuna.tsinghua.edu.cn/simple/aiohttp/
```

如果 `_ssl` 导入失败，说明 Python 编译时没有启用 OpenSSL：

```bash
sudo apt install -y libssl-dev
```

然后重新编译 Python，或者改用预编译 Python。

### 14.4 下载很慢或反复中断

- 换清华/阿里云镜像；
- 增加 `--timeout 120 --retries 20`；
- 用 6.6 的离线 wheel 方案；
- 优先接网线，Wi-Fi 信号弱会放大超时。

### 14.5 MediaMTX 下载后没有 `mediamtx.yml`

先检查压缩包：

```bash
ls -lh /tmp/mediamtx.tar.gz
tar -tzf /tmp/mediamtx.tar.gz | head
```

如果文件只有几 KB 或 `tar` 报错，说明下载失败。

v1.21.4 必须使用：

```text
mediamtx_v1.21.4_linux_arm64.tar.gz
```

不是：

```text
mediamtx_v1.21.4_linux_arm64v8.tar.gz
```

### 14.6 `product-service` 启动失败

```bash
sudo journalctl -u product-service -n 100 --no-pager
```

重点检查：

```bash
readlink -f /opt/product_service_platform/.venv/bin/python
sudo -u psp /opt/product_service_platform/.venv/bin/pip check
sudo -u psp /opt/product_service_platform/.venv/bin/python -m json.tool \
  /opt/product_service_platform/config/app_config.json
sudo ss -lntp | grep 18080
```

### 14.7 浏览器打不开 `18080`

```bash
sudo ss -lntp | grep 18080
curl -fsS http://127.0.0.1:18080/api/health
sudo systemctl status psp-firewall --no-pager
ip -4 addr show wlan0
```

确认 Windows 和板子在同一个网段，且防火墙放行了 `192.168.0.0/16`。

### 14.8 RTSP 404 或“暂无推流”

```bash
sudo systemctl status mediamtx --no-pager
sudo systemctl status rtsp-camera-pusher --no-pager
ffprobe -rtsp_transport tcp rtsp://127.0.0.1:8554/cam
```

常见原因：

- 推流程序没启动；
- 推流路径不是 `/cam`；
- 摄像头被其他程序占用；
- 摄像头不支持所选分辨率/帧率。

### 14.9 摄像头画面黑或帧率只有约 1 FPS

- 检查镜头盖、隐私开关、曝光；
- 不要同时用“本机直连”和“RTSP 推流”打开同一颗摄像头；
- USB 摄像头尽量直连板子 USB 3.0，不要经过无源 Hub；
- 降低分辨率或帧率测试；
- 用 `ffmpeg -f v4l2 -i /dev/video0 -frames:v 1 /tmp/camera.jpg` 直接抓帧确认。

### 14.10 WebRTC 黑屏

按顺序排查：

1. `ffprobe` 确认 RTSP 有画面；
2. 浏览器控制台是否有 WebRTC 错误；
3. `network.webrtc_interface` 是否为 `wlan0`；
4. 防火墙是否放行 `psp` 用户的 UDP 高端口；
5. 尝试把 `webrtc_codec` 从 `h264` 改成 `vp8`。

### 14.11 `ifaddr` 显示 `?`

正常。`ifaddr` 没有 `__version__`，只要导入结果是 `OK` 即可。

### 14.12 `setup-ubuntu.sh` 在“主机名”步骤报 `Access denied`

现象：

```text
[2/6] 主机名: psp-rk3588
Could not set property: Access denied
```

这是部分 LubanCat 镜像的 `systemd-hostnamed` / polkit 限制，不是项目权限问题。
最新版 `setup-ubuntu.sh` 已经自动回退到直接写 `/etc/hostname`。

如果板子上还是旧脚本，手动设置：

```bash
sudo sh -c 'echo psp-rk3588 > /etc/hostname'
sudo hostname psp-rk3588
hostname
```

然后同步 `/etc/hosts`：

```bash
if grep -q '^127\.0\.1\.1' /etc/hosts; then
  sudo sed -i 's/^127\.0\.1\.1.*/127.0.1.1 psp-rk3588/' /etc/hosts
else
  echo '127.0.1.1 psp-rk3588' | sudo tee -a /etc/hosts
fi
```

如果 `hostnamectl` 仍然失败但 `hostname` 命令成功，可以直接继续后面的部署；
mDNS 名称不生效时先用 `http://192.168.20.105:18080` 访问。

### 14.13 `nftables ... Operation not supported`

现象：

```text
/etc/nftables.d/psp.nft:6:1-2: Error: Could not process rule: Operation not supported
table inet psp {
```

这是 LubanCat vendor 内核没有启用 `nf_tables`，不是 nft 命令写错。
可以先用下面的命令确认：

```bash
sudo modprobe nf_tables
sudo nft list tables
```

如果 `modprobe` 提示模块不存在，或 `nft list tables` 仍然报错，说明内核不支持，
只能跳过 nftables 防火墙。

最新版 `setup-ubuntu.sh` 已经会自动跳过并继续部署：

```text
警告: nftables 规则加载失败（内核可能不支持 nf_tables），跳过防火墙
```

此时：

- `psp-firewall` 不会启用，这是预期行为；
- 设备只能接在可信局域网；
- 后续可以换支持 nf_tables 的内核，或改用 iptables 方案补防火墙；
- `product-service`、`mediamtx`、`avahi-daemon` 不受影响。

如果 `nft` 能正常工作但脚本仍失败，检查 `/etc/nftables.d/psp.nft` 里的
`IFACE` 是否确实是 `wlan0`。

### 14.14 保存位置和下载行为

页面不再提供“保存到”下拉框、自定义目录输入框或目录选择器。

- 板子固定保存到：

```text
/opt/product_service_platform/storage/media
```

- 点击“开始录制”，停止后自动下载单个 MP4 到 Windows 的“下载”目录。
- 录制固定为连续单文件，不提供分段下载。
- 页面右侧只保留“开始录制 / 停止录制”和计时，不再显示录制状态、最近保存或存储统计。

如果浏览器没有自动下载：

1. 检查浏览器是否拦截了自动下载；
2. 允许本站点“自动下载多个文件”；
3. 在浏览器下载记录中查看是否被保存到其他目录；
4. 确认 `psp` 用户可写 `storage/media`：

```bash
sudo -u psp touch /opt/product_service_platform/storage/media/test.txt
sudo -u psp rm /opt/product_service_platform/storage/media/test.txt
```

---

## 15. 部署检查清单

- [ ] Debian 源已切换 archive，`apt update` 不再大量 404
- [ ] 时间同步可用
- [ ] 使用 `wlan0`（或已启用的 `eth0`）
- [ ] Python 3.11 已安装，`.venv` 指向 Python 3.11
- [ ] `aiohttp`、`pydantic`、`numpy`、`cv2`、`Pillow`、`aiortc`、`ifaddr` 可导入
- [ ] `pip check` 无 broken requirements
- [ ] `psp` 已加入 `video` 组
- [ ] 项目目录属于 `psp:psp`
- [ ] MediaMTX 位于 `/opt/mediamtx`，压缩包约 30 MB
- [ ] MediaMTX 只监听 `127.0.0.1:8554`
- [ ] `network.webrtc_interface` 是 `wlan0`
- [ ] `product-service`、`mediamtx`、`avahi-daemon` 均为 active
- [ ] `psp-firewall` 为 active（仅内核支持 nftables 时；不支持则跳过）
- [ ] `18080/tcp` 可访问
- [ ] RTSP `/cam` 可被 `ffprobe` 识别
- [ ] 浏览器可播放 WebRTC
- [ ] 打开网页无登录页，直接进入画面
- [ ] 保存位置固定为 `storage/media`
- [ ] 截屏生成 JPG 并自动下载
- [ ] 录屏生成单个 MP4 并自动下载
- [ ] RTSP 地址面板已移除，页面自动连接配置地址
- [ ] 顶部只保留“画面”模块，设置/文件/调试入口已移除
- [ ] 推流已配置开机自启

---

## 16. 变更记录

| 日期 | 变更 |
| --- | --- |
| 2026-11-20 | 合并为最新版部署手册；修正 MediaMTX v1.21.4 ARM64 包名为 `linux_arm64`；修正图片轮播参数为 `--images`；补充 `ifaddr` 版本显示 `?` 的说明、权限问题、离线 wheel、systemd 推流和故障排查。 |
| 2026-11-20 | `setup-ubuntu.sh` 增加 `hostnamectl` 失败回退：直接写 `/etc/hostname` 并执行 `hostname`，仍失败则保留当前主机名继续部署；新增 14.12 排障说明。 |
| 2026-11-20 | `setup-ubuntu.sh` 增加 nftables 不支持时的降级：跳过 `psp-firewall` 并继续安装；新增 14.13 排障说明，检查清单区分 nftables 是否可用。 |
| 2026-11-20 | 明确目录选择器在服务端弹出：无桌面的板子无法打开 `⋯`，应直接输入板子绝对路径；新增 14.14 说明，按钮文案改为“选择设备目录”。 |
| 2026-11-23 | 新增 13.6“重启与停止服务”：标准重启顺序、状态检查、手动摄像头/图片轮播/测试图源重启、全部停止命令。 |
| 2026-11-23 | 界面精简：移除 Source 下拉、TCP 拉流/图像数据行、OSD、硬件控制按钮、右上角角色/用户名、保存到、预计模式、录制状态和连续录制标签；保存位置固定，抓拍/录制后自动下载；录制固定连续单个 MP4，不再分段下载。 |
| 2026-11-23 | 设置页精简：删除“录制”“界面偏好”“WebRTC”“关于系统”，仅保留设备总览、账户、视频采集、存储。 |
| 2026-11-23 | 补充“最短部署路径”、文件位置与自动下载说明、Windows → 板子传输方式（SCP/HTTP/U 盘）；更新当前进度和部署检查清单。 |
| 2026-11-23 | 新增 11.0“RTSP 推流和拉流的关系”和 11.6“如何修改推流 / 拉流地址”：网页临时修改、配置文件永久修改、推流路径、systemd 命令、Windows 推流和验证步骤。 |
| 2026-11-23 | 界面只保留视频播放和录制保存：顶部仅“画面”，移除设置/文件管理/工程调试/快照/自定义命令/日志/任务；右侧只保留录制按钮和计时，MP4 自动下载。 |
| 2026-11-23 | 移除登录页与默认鉴权（`auth.require_auth=false`）；恢复截屏 JPG；左侧可直接修改 RTSP 地址并持久化到 `storage/rtsp_sources.json`；录制期间禁止修改地址。 |
| 2026-11-23 | 移除页面 RTSP 地址面板，改为自动连接服务端配置地址；清理未使用的 JS/CSS；移除 0.5s 周期的设备总览/完整遥测广播，数据源状态改为跳变时推送。 |
| 2026-11-23 | 最小后端重构：删除登录/会话/角色权限、任务、设置、文件管理、日志、诊断、审计、raw_usb、硬件命令、目录选择器；只保留 RTSP、WebRTC、截屏、连续录屏和媒体下载。 |

> 维护约定：以后每次部署命令、路径、版本或配置发生变化，先更新本文，再执行；并在上表追加一行。
