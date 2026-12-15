#!/usr/bin/env bash
# Ubuntu 22.04/24.04 设备端安装脚本（需 root）。
#
# 用法：
#   sudo APP_DIR=/opt/product_service_platform IFACE=eth0 \
#        DEVICE_HOSTNAME=psp-a1b2c3 ./setup-ubuntu.sh
#
# 说明：
# - 设备通过 DHCP 获取地址，主机名固定，便于 mDNS/LLMNR/UDP 发现；
# - MediaMTX 默认只监听 127.0.0.1:8554；摄像头 push 模式由专用生成配置开放 8554；
# - 防火墙只放行 TCP 18080 和 psp 用户的 WebRTC UDP。
set -euo pipefail

# 允许通过环境变量覆盖部署路径/账号/网卡；未指定网卡时取默认路由对应的接口。
# 主机名默认由主机名截取生成，保证在 psp- 前缀下仍有稳定且合法的名字。
APP_DIR="${APP_DIR:-/opt/product_service_platform}"
APP_USER="${APP_USER:-psp}"
IFACE="${IFACE:-$(ip route show default | awk '/default/ {print $5; exit}')}"
DEVICE_HOSTNAME="${DEVICE_HOSTNAME:-psp-$(hostname | tr -cd 'a-zA-Z0-9' | tail -c 6)}"
DISCOVERY_PORT="${DISCOVERY_PORT:-37020}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# 需要 root：后续会写 /etc、创建系统用户并加载 nftables 规则。
if [[ ${EUID} -ne 0 ]]; then
  echo "请用 root 运行: sudo $0" >&2
  exit 1
fi
if [[ -z "${IFACE}" ]]; then
  echo "无法确定网卡，请显式传入 IFACE=eth0" >&2
  exit 1
fi
if [[ ! -d "${APP_DIR}" ]]; then
  echo "目录不存在: ${APP_DIR}" >&2
  exit 1
fi

echo "[1/6] 安装依赖"
# avahi 提供 mDNS；nftables 做默认拒绝防火墙；python3-venv 供应用创建 .venv。
apt-get update
apt-get install -y avahi-daemon avahi-utils nftables python3-venv

echo "[2/6] 主机名: ${DEVICE_HOSTNAME}"
# 固定主机名而非依赖 DHCP 分配的 IP：mDNS 记录与 UDP 发现报文都以它作为设备标识。
# 部分 LubanCat 镜像的 systemd-hostnamed/polkit 会拒绝 hostnamectl（Access denied），
# 此时退回到直接写 /etc/hostname + hostname 命令；仍失败则保留当前主机名并继续部署。
if ! hostnamectl set-hostname "${DEVICE_HOSTNAME}"; then
  echo "警告: hostnamectl 失败，尝试直接写 /etc/hostname"
  if echo "${DEVICE_HOSTNAME}" > /etc/hostname && hostname "${DEVICE_HOSTNAME}"; then
    # 同步 /etc/hosts 的本地主机名映射，保证 sudo/avahi 解析一致。
    if grep -q '^127\.0\.1\.1' /etc/hosts; then
      sed -i "s/^127\.0\.1\.1.*/127.0.1.1 ${DEVICE_HOSTNAME}/" /etc/hosts
    else
      echo "127.0.1.1 ${DEVICE_HOSTNAME}" >> /etc/hosts
    fi
  else
    echo "警告: 主机名设置失败，继续使用当前主机名: $(hostname)"
  fi
fi

echo "[3/6] 用户: ${APP_USER}"
# 使用系统账号且禁用登录 shell，服务以最小权限运行；已存在时保持原状，便于重复执行脚本。
if ! id "${APP_USER}" >/dev/null 2>&1; then
  useradd --system --create-home --shell /usr/sbin/nologin "${APP_USER}"
fi
# 应用目录交由服务账号读写（录像/数据库/日志都落在其下）。
chown -R "${APP_USER}:${APP_USER}" "${APP_DIR}"

echo "[4/6] 安装 systemd / avahi / 防火墙"
# 模板中的 /opt/... 是默认部署路径；这里统一替换为用户实际传入的 APP_DIR。
# image-slideshow.service 的 ExecStart 也指向应用目录，因此同样需要渲染。
sed "s#/opt/product_service_platform#${APP_DIR}#g" \
  "${SCRIPT_DIR}/product-service.service" > /etc/systemd/system/product-service.service
# MediaMTX 固定安装在 /opt/mediamtx，保持原样便于现场替换二进制/配置。
sed "s#/opt/mediamtx#/opt/mediamtx#g" \
  "${SCRIPT_DIR}/mediamtx.service" > /etc/systemd/system/mediamtx.service
sed "s#/opt/product_service_platform#${APP_DIR}#g" \
  "${SCRIPT_DIR}/image-slideshow.service" > /etc/systemd/system/image-slideshow.service
# Avahi 服务描述放到系统目录后，avahi-daemon 会自动发布 _http._tcp 记录。
install -m 0644 "${SCRIPT_DIR}/avahi-product-service.service" \
  /etc/avahi/services/product-service.service

# 防火墙模板含 @IFACE@/@UID@/@DISCOVERY_PORT@ 占位符：分别绑定业务网卡、
# psp 用户 UID（WebRTC UDP 白名单）与发现端口，再立即加载使规则生效。
mkdir -p /etc/nftables.d
UID_VALUE="$(id -u "${APP_USER}")"
sed -e "s/@IFACE@/${IFACE}/g" -e "s/@UID@/${UID_VALUE}/g" \
  -e "s/@DISCOVERY_PORT@/${DISCOVERY_PORT}/g" \
  "${SCRIPT_DIR}/psp-firewall.nft" > /etc/nftables.d/psp.nft
install -m 0644 "${SCRIPT_DIR}/psp-firewall.service" /etc/systemd/system/psp-firewall.service

# 部分 LubanCat vendor 内核没有启用 nf_tables，nft 会报
# "Operation not supported"。此时跳过防火墙但继续部署，避免整个安装中断。
FIREWALL_READY=0
if nft -f /etc/nftables.d/psp.nft; then
  FIREWALL_READY=1
  echo "nftables 规则已加载"
else
  echo "警告: nftables 规则加载失败（内核可能不支持 nf_tables），跳过防火墙"
  echo "      当前请只在可信局域网使用；后续换内核或改用 iptables 再补防火墙。"
fi

echo "[5/6] 写入应用网络配置"
# 把网卡与发现端口写回应用配置：WebRTC 需要显式指定对外网卡，UDP 发现需要端口一致。
CONFIG_FILE="${APP_DIR}/config/app_config.json"
if [[ -f "${CONFIG_FILE}" ]]; then
  # 用内联 Python 修改 JSON，保留其他已有配置（仅覆盖 network 下的三个键）。
  python3 - "${CONFIG_FILE}" "${IFACE}" "${DISCOVERY_PORT}" <<'PY'
import json
import sys

path, interface, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
with open(path, "r", encoding="utf-8") as handle:
    data = json.load(handle)
network = data.setdefault("network", {})
# 打开 UDP 发现，保证 Windows 观看端能自动找到设备。
network["discovery"] = True
network["discovery_port"] = port
# 指定 WebRTC 使用的网卡，避免多网卡设备选到 Docker/虚拟网卡地址。
network["webrtc_interface"] = interface
with open(path, "w", encoding="utf-8") as handle:
    json.dump(data, handle, ensure_ascii=False, indent=2)
    handle.write("\n")  # 保持 POSIX 文本文件以换行结尾。
print(f"network.webrtc_interface={interface}")
PY
else
  echo "警告: 未找到 ${CONFIG_FILE}，请手动设置 network.webrtc_interface=${IFACE}"
fi

echo "[6/6] 启用服务"
# daemon-reload 让刚写入的单元可见；防火墙先于业务服务启用，避免启动窗口期裸奔。
systemctl daemon-reload
systemctl enable --now avahi-daemon
if [[ "${FIREWALL_READY}" -eq 1 ]]; then
  systemctl enable --now psp-firewall.service || true
else
  systemctl disable psp-firewall.service 2>/dev/null || true
  echo "警告: 内核不支持 nftables，psp-firewall 未启用"
fi
# MediaMTX / 产品服务失败不阻断安装流程（例如二进制尚未放入 /opt/mediamtx），
# 由操作者根据后续提示排查。
systemctl enable --now mediamtx.service || true
systemctl enable --now product-service.service || true
# 图片轮播默认不启用；需要时手动 systemctl enable --now image-slideshow.service

echo
echo "安装完成。请确认:"
echo "  1. ${APP_DIR}/.venv 已安装依赖"
echo "  2. MediaMTX 默认 rtspAddress: 127.0.0.1:8554；摄像头接入用 camera_feed 生成配置"
echo "  3. 设备 IP: $(ip -4 addr show "${IFACE}" | awk '/inet / {print $2; exit}')"
echo "  4. 访问: http://$(hostname).local:18080"
echo "  5. Windows 发现: python tools/find_device.py"
