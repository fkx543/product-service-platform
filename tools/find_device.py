"""观看电脑侧：通过 UDP 广播发现产品服务设备。

为什么需要它：
- 设备使用 DHCP，IP 会变化；
- Windows 不一定能解析 ``.local``（取决于版本/Bonjour）；
- LLMNR 可能被企业策略禁用。

本工具只依赖 Python 标准库，不需要安装项目依赖：

    python tools/find_device.py
    python tools/find_device.py --open
    python tools/find_device.py --timeout 3 --json
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import time
import webbrowser


def discover(port: int = 37020, timeout: float = 5.0) -> list[dict]:
    """监听 UDP 37020，并主动发送 psp.discover 请求。

    返回去重后的设备列表。``source_ip`` 是实际收到响应的源地址，
    通常比报文里的地址列表更接近“当前可达地址”。

    参数:
        port: 发现端口，需与设备端 ``network.discovery_port`` 一致。
        timeout: 监听总时长（秒），至少按 0.5 秒处理。

    返回:
        按设备 ``id`` 排序的广播报文列表；每项附加 ``source_ip``。

    副作用:
        占用本地 UDP 端口；向 255.255.255.255 发送广播，需要网络允许广播。
    """

    # 发现到的设备映射
    devices: dict[str, dict] = {}
    # UDP 套接字
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # 允许向受限广播地址发包；否则 sendto 会直接报 PermissionError。
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(0.5)
    try:
        try:
            sock.bind(("", port))
        except OSError:
            # 端口被占用时仍可接收单播响应；广播可能收不到。
            pass
        # 发现请求报文
        request = json.dumps({"type": "psp.discover", "version": 1}).encode("utf-8")
        # 监听截止时间
        deadline = time.time() + max(0.5, timeout)
        # 循环“发请求 + 收响应”：不同设备响应时间不一致，单次广播容易漏掉慢设备。
        while time.time() < deadline:
            try:
                sock.sendto(request, ("255.255.255.255", port))
            except OSError:
                pass
            try:
                # data/address：响应字节与来源地址
                data, address = sock.recvfrom(8192)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                # 解析后的广播报文
                payload = json.loads(data.decode("utf-8", "replace"))
            except (ValueError, TypeError):
                continue
            # 只接受设备公告，忽略同网段其他程序的 UDP 杂包。
            if payload.get("type") != "psp.announce":
                continue
            # 设备唯一标识
            device_id = str(payload.get("id") or payload.get("hostname") or address[0])
            payload["source_ip"] = address[0]
            devices[device_id] = payload
    finally:
        sock.close()
    return sorted(devices.values(), key=lambda item: str(item.get("id") or ""))


def urls(device: dict) -> list[str]:
    """生成候选访问地址：优先当前可达 IP，其次 mDNS 名称。

    参数:
        device: 单条发现结果，读取 ``source_ip`` / ``fqdn`` / ``port``。

    返回:
        按优先级排列的 HTTP URL 列表；两者都缺失时返回空列表。
    """

    # 服务端口
    port = device.get("port") or 18080
    # 候选访问地址
    result = []
    # 响应来源 IP
    source_ip = device.get("source_ip")
    if source_ip:
        result.append(f"http://{source_ip}:{port}")
    # mDNS 名称
    fqdn = device.get("fqdn")
    if fqdn:
        result.append(f"http://{fqdn}:{port}")
    return result


def main(argv: list[str] | None = None) -> int:
    """命令行入口：发现设备并按文本或 JSON 输出。

    参数:
        argv: 参数列表；``None`` 时使用 ``sys.argv``。

    返回:
        发现到设备返回 0，否则返回 1（便于脚本判断并触发重试）。

    副作用:
        可能打开系统默认浏览器（``--open``）。
    """

    # 命令行解析器
    parser = argparse.ArgumentParser(description="发现局域网内的产品服务设备")
    parser.add_argument("--port", type=int, default=37020, help="UDP 发现端口，默认 37020")
    parser.add_argument("--timeout", type=float, default=5.0, help="监听秒数")
    parser.add_argument("--open", action="store_true", help="发现后打开第一台设备的 Web 控制台")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    # 解析后的命令行参数
    args = parser.parse_args(argv)

    # 发现到的设备列表
    devices = discover(port=args.port, timeout=args.timeout)
    if args.json:
        print(json.dumps(devices, ensure_ascii=False, indent=2))
    elif not devices:
        print("未发现设备。请确认：")
        print("  1. 设备与电脑在同一局域网/同一交换机")
        print("  2. 设备端的 UDP 发现已开启（network.discovery=true）")
        print("  3. 防火墙允许 UDP 37020")
    else:
        # index/device：序号与设备信息
        for index, device in enumerate(devices, 1):
            print(f"[{index}] {device.get('name') or device.get('id')}")
            print(f"    id      : {device.get('id')}")
            print(f"    hostname: {device.get('fqdn') or device.get('hostname')}")
            # url：候选访问地址
            for url in urls(device):
                print(f"    访问    : {url}")
            print(f"    版本    : {device.get('app_version') or device.get('version')}")
        if args.open:
            # 第一台设备
            first = devices[0]
            # 待打开的访问地址
            target = urls(first)[0] if urls(first) else None
            if target:
                webbrowser.open(target)
    return 0 if devices else 1


if __name__ == "__main__":
    sys.exit(main())
