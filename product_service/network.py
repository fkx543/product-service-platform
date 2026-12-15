"""动态局域网支持：网卡地址、网络变化监听与 UDP 设备发现。

背景
----
设备通过 DHCP 接入不同网络，IP 不固定，因此不能把 IP 当作设备身份。
观看端（Windows）优先使用以下地址访问：

1. ``http://<hostname>.local:18080``  —— mDNS / avahi
2. ``http://<hostname>:18080``         —— LLMNR / 路由器 DHCP DNS
3. ``http://<当前IP>:18080``           —— UDP 发现工具得到

本模块负责三件事：

- 枚举当前 IPv4 网卡，选出用于 WebRTC host candidate 的地址；
- 监听地址变化，发布 ``network.changed``，让浏览器重建 WebRTC；
- 通过 UDP 37020 广播/响应设备信息，供 Windows 端发现。

设计约束
--------
- 设备可能同时存在 Docker、VirtualBox、Wi-Fi 等虚拟网卡；
- 不能因为地址变化重启 ``product-service``，否则会打断正在进行的录制；
- 发现协议只暴露设备 ID、主机名、IP、端口和版本，不包含任何凭据。
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import logging
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

import ifaddr

from . import __version__
from .config import AppConfig
from .events import DEVELOPER, PUBLIC, EventBus
from .utils import now_iso

LOGGER = logging.getLogger("product_service.network")  # 模块日志器

# 观看端发现协议使用固定 UDP 端口；设备广播与观看端 discover 请求共用。
DISCOVERY_PORT = 37020
# 设备每 2 秒广播一次，观看端通常监听 4–5 秒即可发现。
DISCOVERY_INTERVAL_S = 2.0
# 网络地址轮询间隔；DHCP 续租/换网通常在数秒内被检测到。
NETWORK_POLL_S = 3.0


@dataclass(frozen=True)
class InterfaceAddress:
    """一张网卡上的一个 IPv4 地址（已排除回环）。"""

    interface: str      # 网卡名，例如 eth0 / enp3s0
    address: str        # IPv4 地址
    prefix: int         # 子网前缀长度，例如 24
    broadcast: str | None = None  # 该子网的广播地址，用于 UDP 发现


def _build_interface_address(interface: str, value: str, prefix: int) -> InterfaceAddress | None:
    """校验并构造 InterfaceAddress；非法地址/回环地址返回 None。"""
    # 只接受合法 IPv4 且排除回环，避免把 127.0.0.1 写进 WebRTC 候选
    try:
        network = ipaddress.ip_network(f"{value}/{prefix}", strict=False)  # 构造网段对象
    except ValueError:
        return None
    if not isinstance(network, ipaddress.IPv4Network) or network.is_loopback:
        return None
    return InterfaceAddress(
        interface=interface,
        address=value,
        prefix=prefix,
        broadcast=str(network.broadcast_address),
    )


def ipv4_interfaces() -> list[InterfaceAddress]:
    """返回当前所有非回环 IPv4 网卡地址。

    使用 ifaddr 而不是 psutil，避免额外依赖；ifaddr 也是 aiortc/aioice 的
    依赖，因此 WebRTC 可用的环境一定能用。
    """

    result: list[InterfaceAddress] = []  # 收集有效网卡地址
    try:
        adapters = ifaddr.get_adapters()  # 系统网卡列表
    except Exception:  # pragma: no cover - 极端系统环境
        return result
    for adapter in adapters:  # 遍历每张网卡
        name = str(getattr(adapter, "nice_name", "") or "")  # 网卡显示名
        for item in adapter.ips:  # 遍历网卡上的 IP
            if not isinstance(item.ip, str):
                continue
            address = _build_interface_address(name, item.ip, int(item.network_prefix))  # 校验后的地址
            if address is not None:
                result.append(address)
    return result


def hostname(configured: str = "") -> str:
    """返回设备短主机名；配置优先，否则使用系统 hostname。"""

    value = (configured or socket.gethostname() or "product-service").strip()  # 配置值或系统主机名
    return value.split(".")[0]


def fqdn(configured: str = "") -> str:
    """返回 mDNS 使用的 FQDN，例如 ``psp-a1b2c3.local``。"""

    return f"{hostname(configured)}.local"


def _linux_default_interface() -> str | None:
    """从 /proc/net/route 读取默认路由网卡；非 Linux 返回 None。"""
    try:
        with open("/proc/net/route", "r", encoding="utf-8") as handle:  # 路由表文件
            next(handle, None)  # 跳过表头
            for line in handle:  # 逐行解析路由
                fields = line.split()  # 按空白拆分字段
                if len(fields) >= 3 and fields[1] == "00000000":
                    return fields[0]
    except OSError:
        return None
    return None


def pick_default_interface() -> str | None:
    """选择默认上网/主用网卡；找不到默认路由时选第一个可用有线网卡。"""

    default = _linux_default_interface()  # 默认路由网卡
    if default:
        return default
    items = ipv4_interfaces()  # 全部有效网卡地址
    if not items:
        return None
    # 优先非链路本地、非虚拟网卡；Windows 开发机也能得到合理结果
    def score(item: InterfaceAddress) -> tuple[int, int, str]:
        """为网卡打分：优先非虚拟、非链路本地，最后按名称排序保证稳定。"""
        # token：虚拟网卡关键字
        virtual = any(
            token in item.interface.lower()
            for token in ("virtual", "vmware", "vbox", "docker", "vethernet", "loopback", "wsl")
        )
        link_local = item.address.startswith("169.254.")  # 是否链路本地地址
        return (1 if virtual else 0, 1 if link_local else 0, item.interface)

    return sorted(items, key=score)[0].interface


def interface_addresses(interface: str) -> list[str]:
    """返回指定网卡当前所有 IPv4 地址。"""

    # 筛选指定网卡的 IPv4 地址
    return [item.address for item in ipv4_interfaces() if item.interface == interface]


def pick_webrtc_ip(interface: str = "") -> str | None:
    """返回用于 WebRTC host candidate 的当前 IPv4 地址。

    选择顺序：
    1. 显式配置的 ``network.webrtc_interface``；
    2. Linux 默认路由网卡；
    3. 第一个非虚拟、非链路本地网卡。
    """

    selected = (interface or "").strip()  # 显式配置的网卡名
    if selected and selected != "auto":
        addresses = interface_addresses(selected)  # 该网卡当前地址
        if addresses:
            return addresses[0]
    # 显式网卡暂时不可用时继续走默认路由回退，避免换网瞬间返回 None
    default = pick_default_interface()  # 默认路由网卡
    if default:
        addresses = interface_addresses(default)  # 默认网卡地址
        if addresses:
            return addresses[0]
    items = ipv4_interfaces()  # 全部候选地址
    return items[0].address if items else None


def install_ice_address_filter(interface: str) -> None:
    """把 aiortc/aioice 的 host candidate 限制到指定网卡。

    为什么需要：
    aiortc 1.16 / aioice 0.13 没有公开的 interface 或 port_range 参数，
    默认会把所有网卡地址都写进 SDP。Ubuntu 设备上常见 Docker、virbr、
    Wi-Fi 等地址，浏览器可能选择不可达候选，表现为“页面能开、视频黑屏”。

    实现方式：
    对 ``aioice.ice.get_host_addresses`` 做一次受控包装，只保留目标网卡
    当前地址。只在显式配置 ``network.webrtc_interface`` 时启用；默认不改变
    单网卡部署行为。过滤器每次 gathering 时重新读取地址，因此 DHCP 换 IP
    后新会话仍能拿到正确地址。
    """

    selected = (interface or "").strip()  # 目标网卡名
    if not selected or selected == "auto":
        return
    try:
        from aioice import ice as aioice_ice  # aioice 的 ICE 模块
    except Exception:  # pragma: no cover - aiortc 未安装
        return
    current = aioice_ice.get_host_addresses  # 现有地址枚举函数
    if getattr(current, "_psp_interface_filter", False):
        return
    original = current  # 备份原函数

    def _filtered(use_ipv4: bool, use_ipv6: bool) -> list[str]:
        """包装 aioice 地址枚举，仅保留目标网卡地址；网卡暂时无地址时保持原行为。"""
        addresses = original(use_ipv4, use_ipv6)  # 原始候选地址
        allowed = set(interface_addresses(selected))  # 允许的网卡地址
        if not allowed:
            # 网卡暂时没有地址（例如 DHCP 续租瞬间）时保持原行为，避免
            # 直接生成空候选导致 WebRTC 完全无法建立。
            return addresses
        # 只保留目标网卡上的地址
        return [address for address in addresses if address in allowed]

    _filtered._psp_interface_filter = True  # type: ignore[attr-defined]
    aioice_ice.get_host_addresses = _filtered  # type: ignore[assignment]
    LOGGER.info("WebRTC ICE 地址已限定到网卡 %s", selected)


def network_snapshot(cfg: AppConfig) -> dict[str, Any]:
    """生成当前网络快照，供事件、诊断和 UDP 发现共用。

    字段：
    - ``hostname`` / ``fqdn``：稳定设备身份；
    - ``addresses``：网卡、IPv4、前缀；
    - ``webrtc_ip``：当前建议的 WebRTC 地址；
    - ``updated_at``：快照时间。
    """

    items = ipv4_interfaces()  # 全部网卡地址
    selected = (cfg.network.webrtc_interface or "").strip()  # 配置的网卡名
    # 配置了有线网卡时只暴露该网卡，避免把 Docker/VirtualBox 地址广播出去，
    # 也避免切换虚拟网卡时误触发 network.changed。
    if selected and selected != "auto":
        filtered = [item for item in items if item.interface == selected]  # 仅保留目标网卡
        if filtered:
            items = filtered  # 使用过滤后的地址
    return {
        "hostname": hostname(cfg.network.hostname),
        "fqdn": fqdn(cfg.network.hostname),
        "addresses": [
            {
                "interface": item.interface,
                "address": item.address,
                "prefix": item.prefix,
            }
            for item in items  # 遍历网卡地址
        ],
        "webrtc_ip": pick_webrtc_ip(cfg.network.webrtc_interface),
        "updated_at": now_iso(),
    }


class NetworkWatcher:
    """轮询网卡地址，变化时广播事件并触发 WebRTC 重建。

    只比较「主机名 + 网卡/IP 集合」，不比较顺序；因此 DHCP 续租到同一地址
    不会误报。地址变化时：
    1. 发布 public 的 ``network.changed``（只含主机名，避免泄露网络细节）；
    2. 发布 developer 的 ``network.changed``（含完整地址）；
    3. 调用回调关闭旧 WebRTC 会话，浏览器收到事件后重新 offer。
    """

    def __init__(
        self,
        cfg: AppConfig,
        bus: EventBus,
        on_change: Callable[[], Any] | None = None,
        *,
        interval: float = NETWORK_POLL_S,
    ) -> None:
        """保存配置、事件总线、变化回调与轮询间隔（不低于 0.5 秒）。"""
        self._cfg = cfg  # 全局应用配置
        self._bus = bus  # 事件总线
        self._on_change = on_change  # 地址变化回调
        self._interval = max(0.5, interval)  # 轮询间隔（秒）

    @staticmethod
    def _key(snapshot: dict[str, Any]) -> tuple[Any, ...]:
        """生成用于比较的稳定键，地址顺序变化不算网络变化。"""

        addresses = tuple(  # 排序后的网卡地址集合
            sorted(
                (item["interface"], item["address"])
                for item in snapshot.get("addresses") or []  # 遍历地址项
            )
        )
        return snapshot.get("hostname"), addresses

    async def run(self) -> None:
        """轮询网络快照，地址集合变化时广播事件并触发回调；启动先取基线避免误报。"""
        # 启动时先记录基线，避免服务刚启动就误报一次 network.changed。
        previous = self._key(network_snapshot(self._cfg))  # 上次网络指纹
        while True:
            await asyncio.sleep(self._interval)
            current_snapshot = network_snapshot(self._cfg)  # 当前网络快照
            current = self._key(current_snapshot)  # 当前网络指纹
            if current == previous:
                continue
            previous = current  # 更新比较基线
            LOGGER.warning("网络地址发生变化: %s", current)
            self._bus.publish(
                "network.changed",
                {
                    "changed": True,
                    "hostname": current_snapshot["hostname"],
                    "fqdn": current_snapshot["fqdn"],
                },
                scope=PUBLIC,
                source="NetworkWatcher",
            )
            self._bus.publish(
                "network.changed",
                current_snapshot,
                scope=DEVELOPER,
                source="NetworkWatcher",
            )
            if self._on_change is not None:
                try:
                    result = self._on_change()  # 回调返回值
                    if inspect.isawaitable(result):
                        await result
                except Exception:  # pragma: no cover - 通知失败不能终止监听
                    LOGGER.exception("网络变化回调失败")


class DiscoveryBroadcaster:
    """通过 UDP 广播设备信息，供 Windows 端 find_device.py 发现。

    协议（JSON）：
    - 设备周期发送 ``{"type": "psp.announce", ...}``；
    - 观看端可发送 ``{"type": "psp.discover"}``，设备单播回复 announce。

    announce 包含：设备 ID、主机名、FQDN、当前 IP 列表、端口、版本、
    WebRTC 建议地址。不包含用户名、密码、文件或任务信息。
    """

    def __init__(self, cfg: AppConfig, *, port: int = DISCOVERY_PORT) -> None:
        """保存配置、端口以及后台线程与套接字状态。"""
        self._cfg = cfg  # 全局应用配置
        self._port = port  # UDP 发现端口
        self._stop = threading.Event()  # 线程停止信号
        self._thread: threading.Thread | None = None  # 广播线程
        self._sock: socket.socket | None = None  # UDP 套接字

    def start(self) -> None:
        """启动后台线程；重复调用是幂等的。"""

        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(  # 后台广播线程
            target=self._run,
            name="psp-discovery",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """停止广播并关闭 UDP socket。"""

        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self._thread = None  # 清空线程引用
        self._sock = None  # 清空套接字引用

    def payload(self) -> dict[str, Any]:
        """构造当前 announce 报文；每次发送都重新读取 IP，支持 DHCP 变化。"""

        snapshot = network_snapshot(self._cfg)  # 当前网络快照
        return {
            "type": "psp.announce",
            "version": 1,                 # 发现协议版本
            "app_version": __version__,   # 产品服务版本
            "id": snapshot["hostname"],   # 稳定设备 ID
            "hostname": snapshot["hostname"],
            "fqdn": snapshot["fqdn"],
            "name": self._cfg.device.name,
            "model": self._cfg.device.model,
            "port": self._cfg.server.port,
            "addresses": [item["address"] for item in snapshot["addresses"]],
            "webrtc_ip": snapshot["webrtc_ip"],
            "ts": time.time(),
        }

    def _targets(self) -> list[str]:
        """返回广播目标：受限广播 + 当前网卡子网广播。"""

        targets = {"255.255.255.255"}  # 广播目标集合
        selected = (self._cfg.network.webrtc_interface or "").strip()  # 配置的网卡名
        for item in ipv4_interfaces():  # 遍历网卡地址
            if selected and selected != "auto" and item.interface != selected:
                continue
            if item.broadcast:
                targets.add(item.broadcast)
        return sorted(targets)

    def _send(self, payload: bytes, address: tuple[str, int] | None = None) -> None:
        """发送报文；address 为空时向所有广播目标发送。"""

        if self._sock is None:
            return
        # 发送目标列表
        destinations = [address] if address else [(target, self._port) for target in self._targets()]
        for destination in destinations:  # 逐个目标发送
            if destination is None:
                continue
            try:
                self._sock.sendto(payload, destination)
            except OSError:
                continue

    def _run(self) -> None:
        """后台线程：绑定 UDP 端口、周期广播 announce 并单播响应 discover 请求。"""
        # 绑定 37020 既用于接收 discover 请求，也用于发送广播。
        # SO_REUSEADDR 允许观看端/其他工具同时监听同一端口（尽力而为）。
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)  # UDP 套接字
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(0.5)
        try:
            sock.bind(("", self._port))
        except OSError as exc:  # 端口绑定失败
            # 端口被占用时仍然可以发送广播，只是收不到 discover 请求。
            LOGGER.warning("UDP 发现端口 %s 绑定失败: %s", self._port, exc)
        self._sock = sock  # 保存套接字
        last_announce = 0.0  # 上次广播时间
        try:
            while not self._stop.is_set():
                now = time.time()  # 当前时间
                if now - last_announce >= DISCOVERY_INTERVAL_S:
                    last_announce = now  # 更新广播时间
                    self._send(json.dumps(self.payload(), ensure_ascii=False).encode("utf-8"))
                try:
                    data, address = sock.recvfrom(4096)  # 报文内容与来源地址
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    message = json.loads(data.decode("utf-8", "replace"))  # 解析后的报文
                except (ValueError, TypeError):
                    continue
                if message.get("type") in {"psp.discover", "discover"}:
                    # 观看端主动发现时，单播回复到请求方地址，避免依赖
                    # 255.255.255.255 在当前网络中的路由行为。
                    self._send(
                        json.dumps(self.payload(), ensure_ascii=False).encode("utf-8"),
                        address,
                    )
        finally:
            try:
                sock.close()
            except OSError:
                pass
            self._sock = None  # 清空套接字引用


def discover_devices(timeout: float = 5.0, port: int = DISCOVERY_PORT) -> list[dict[str, Any]]:
    """观看端发现：监听广播并主动发送 discover 请求。

    注意：浏览器无法直接使用 UDP，因此该函数用于 Python 工具
    （find_device.py / local_receiver.py），不是 Web 前端接口。
    """

    devices: dict[str, dict[str, Any]] = {}  # 按设备 ID 收集结果
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)  # UDP 套接字
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(0.5)
    try:
        sock.bind(("", port))
    except OSError:
        # 端口被其他发现程序占用时仍可收单播/广播响应，但可能收不到
        pass
    request = json.dumps({"type": "psp.discover", "version": 1}).encode("utf-8")  # 发现请求报文
    deadline = time.time() + max(0.5, timeout)  # 发现截止时间
    try:
        while time.time() < deadline:
            # 受限广播在单网卡/默认路由下最通用；多网卡观看端可能还需要
            # 指定子网广播，find_device.py 会额外输出 source_ip。
            for target in ("255.255.255.255",):  # 广播地址
                try:
                    sock.sendto(request, (target, port))
                except OSError:
                    pass
            try:
                data, address = sock.recvfrom(8192)  # 报文内容与来源地址
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                payload = json.loads(data.decode("utf-8", "replace"))  # 解析后的报文
            except (ValueError, TypeError):
                continue
            if payload.get("type") != "psp.announce":
                continue
            # 同一个设备可能从多个网卡广播；按稳定 ID 去重，保留最后一个
            # 报文，并把收到报文的源 IP 作为可达地址提示。
            device_id = str(payload.get("id") or payload.get("hostname") or address[0])  # 稳定设备 ID
            payload["source_ip"] = address[0]  # 记录来源 IP
            devices[device_id] = payload  # 按设备 ID 去重
    finally:
        sock.close()
    return sorted(devices.values(), key=lambda item: str(item.get("id") or ""))
