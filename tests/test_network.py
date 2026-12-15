"""动态局域网工具：主机名、网卡枚举、发现报文与配置。"""

from __future__ import annotations

from product_service.network import (
    DiscoveryBroadcaster,
    NetworkWatcher,
    fqdn,
    hostname,
    ipv4_interfaces,
    network_snapshot,
    pick_webrtc_ip,
)


def test_hostname_and_fqdn():
    """主机名只保留首段，FQDN 统一补 ``.local`` 后缀以适配 mDNS。"""

    assert hostname("psp-a1b2c3") == "psp-a1b2c3"
    assert hostname("psp-a1b2c3.lan") == "psp-a1b2c3"
    assert fqdn("psp-a1b2c3") == "psp-a1b2c3.local"


def test_ipv4_interfaces_are_non_loopback():
    """网卡枚举结果不得包含回环地址（否则发现报文会指向本机）。"""

    # 遍历网卡信息
    for item in ipv4_interfaces():
        assert item.address != "127.0.0.1"
        assert not item.address.startswith("127.")


def test_network_snapshot_and_discovery_payload(cfg):
    """网络快照字段齐全，发现报文携带服务端口/主机名/FQDN 且类型正确。"""

    # 网络快照
    snapshot = network_snapshot(cfg)
    assert snapshot["hostname"]
    assert snapshot["fqdn"].endswith(".local")
    assert isinstance(snapshot["addresses"], list)
    assert "webrtc_ip" in snapshot

    # 发现广播器
    broadcaster = DiscoveryBroadcaster(cfg, port=cfg.network.discovery_port)
    # 广播报文内容
    payload = broadcaster.payload()
    assert payload["type"] == "psp.announce"
    assert payload["port"] == cfg.server.port
    assert payload["id"] == snapshot["hostname"]
    assert payload["fqdn"] == snapshot["fqdn"]


def test_network_change_key_tracks_ip():
    """网络变化键在 IP 变化时必须改变，相同地址时保持一致（避免无谓重启）。"""

    # 初始网络快照
    first = {
        "hostname": "psp-a1b2c3",
        "addresses": [{"interface": "eth0", "address": "192.168.1.10"}],
    }
    # 相同地址的副本
    same = {
        "hostname": "psp-a1b2c3",
        "addresses": [{"interface": "eth0", "address": "192.168.1.10"}],
    }
    # IP 变更后的副本
    moved = {
        "hostname": "psp-a1b2c3",
        "addresses": [{"interface": "eth0", "address": "10.0.0.15"}],
    }
    assert NetworkWatcher._key(first) == NetworkWatcher._key(same)
    assert NetworkWatcher._key(first) != NetworkWatcher._key(moved)


def test_pick_webrtc_ip_returns_current_address(cfg):
    """WebRTC 选中的地址必须来自当前网卡列表（或为 None）。"""

    # WebRTC 选中的地址
    selected = pick_webrtc_ip(cfg.network.webrtc_interface)
    # 当前网卡地址列表
    addresses = [item.address for item in ipv4_interfaces()]
    if addresses:
        assert selected in addresses or selected is None
