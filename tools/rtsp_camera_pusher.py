#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本机摄像头 RTSP 自动推流工具（配合 MediaMTX + FFmpeg）。

自动检测 Windows DirectShow 或 Linux V4L2 摄像头，并推流到：
    rtsp://127.0.0.1:8554/cam

示例：
    python tools/rtsp_camera_pusher.py
    python tools/rtsp_camera_pusher.py --url rtsp://127.0.0.1:8554/cam --size 1280x720
    python tools/rtsp_camera_pusher.py --list
"""

from __future__ import annotations

import argparse
import platform
import re
import shutil
import subprocess
import sys

# 默认 RTSP 地址
DEFAULT_URL = "rtsp://127.0.0.1:8554/cam"


def ensure_ffmpeg() -> str:
    """确认 FFmpeg 可用并返回可执行文件路径。

    返回:
        ``shutil.which`` 解析到的绝对路径。

    异常:
        ``SystemExit(2)``：PATH 中找不到 ffmpeg，提示用户安装。
    """

    # FFmpeg 可执行路径
    path = shutil.which("ffmpeg")
    if not path:
        print("未找到 ffmpeg，请安装并加入 PATH。", file=sys.stderr)
        sys.exit(2)
    return path


def list_windows_devices(ffmpeg: str) -> list[str]:
    """枚举 Windows DirectShow 视频输入设备名称。

    参数:
        ffmpeg: FFmpeg 可执行文件路径。

    返回:
        设备名列表（按 FFmpeg 输出顺序）；解析不到时为空列表。

    副作用:
        会启动一次短命 ffmpeg 进程；``dshow`` 的输入名故意用 ``dummy``，
        因为我们只关心设备列表，不真正打开摄像头。
    """

    # 设备列表命令结果
    completed = subprocess.run(
        [ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )
    # FFmpeg 把设备列表打印到 stderr，这里两路都拼接以兼容不同版本。
    # FFmpeg 合并输出
    output = (completed.stderr or "") + (completed.stdout or "")
    return re.findall(r'"([^"]+)"\s*\(video\)', output)


def choose_windows_camera(ffmpeg: str, requested: str | None) -> str:
    """选择要采集的 Windows 摄像头。

    参数:
        ffmpeg: FFmpeg 可执行文件路径。
        requested: 用户显式指定的设备名；为 ``None`` 时取第一个检测到的设备。

    返回:
        实际使用的设备名。

    异常:
        ``SystemExit(1)``：未检测到任何摄像头（未连接、被占用或缺少 ffmpeg）。
    """

    # 检测到的设备名列表
    devices = list_windows_devices(ffmpeg)
    if requested:
        if requested in devices or not devices:
            return requested
        print(f"未在设备列表中找到 [{requested}]，检测到: {devices}", file=sys.stderr)
    if not devices:
        print(
            "未通过 ffmpeg dshow 检测到摄像头。\n"
            "请确认摄像头已连接、未被其他应用占用，且 ffmpeg 在 PATH 中。",
            file=sys.stderr,
        )
        sys.exit(1)
    print(f"已检测到本机摄像头: [{devices[0]}]")
    return devices[0]


def build_command(
    ffmpeg: str,
    os_name: str,
    device: str,
    url: str,
    size: str,
    fps: int,
    bitrate: str,
    transport: str = "udp",
) -> list[str]:
    """构造本机摄像头推流命令。

    参数:
        ffmpeg: FFmpeg 可执行文件路径（只出现一次，作为 argv[0]）。
        os_name: ``platform.system()`` 的结果，决定 dshow 还是 v4l2 输入。
        device: Windows 设备名或 Linux 设备节点。
        url: RTSP 目标地址。
        size: ``WIDTHxHEIGHT`` 分辨率字符串。
        fps: 采集与输出帧率。
        bitrate: x264 目标码率。
        transport: RTSP 传输协议，默认 udp（局域网延迟更低）。

    返回:
        可直接交给 ``subprocess.call`` 的参数列表。

    异常:
        ``ValueError``：``size`` 不符合 ``WxH`` 格式。
    """

    # width/height：目标宽高
    width, height = (int(part) for part in size.lower().split("x", 1))
    # 共用编码/封装参数：ultrafast + zerolatency + 无 B 帧，优先保证实时性而非压缩率。
    # 通用编码与封装参数
    common = [
        "-hide_banner",
        "-loglevel",
        "warning",
        "-pix_fmt",
        "yuv420p",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-tune",
        "zerolatency",
        "-bf",
        "0",
        "-g",
        str(max(1, fps)),
        "-b:v",
        bitrate,
        # 低延迟：不缓存输入、关闭 mux 预缓冲与最大延迟
        "-fflags",
        "nobuffer",
        "-flags",
        "low_delay",
        "-max_delay",
        "0",
        "-muxdelay",
        "0",
        "-muxpreload",
        "0",
        "-f",
        "rtsp",
        "-rtsp_transport",
        transport,
        url,
    ]
    if os_name == "Windows":
        return [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "warning",
            "-f",
            "dshow",
            "-rtbufsize",
            "8M",
            "-framerate",
            str(fps),
            "-video_size",
            f"{width}x{height}",
            "-i",
            f"video={device}",
        ] + common
    return [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "warning",
        "-f",
        "v4l2",
        "-framerate",
        str(fps),
        "-video_size",
        f"{width}x{height}",
        "-i",
        device,
    ] + common


def main() -> int:
    """命令行入口：检测摄像头并阻塞运行 FFmpeg 推流。

    返回:
        FFmpeg 的退出码；Ctrl+C 中断时返回 0。

    副作用:
        启动子进程占用摄像头设备；Windows 下若设备被其他程序占用会直接失败。
    """

    # 命令行解析器
    parser = argparse.ArgumentParser(description="本机摄像头 RTSP 推流")
    parser.add_argument("--url", default=DEFAULT_URL, help=f"RTSP 目标（默认 {DEFAULT_URL}）")
    parser.add_argument("--device", default=None, help="Windows 摄像头名称；Linux 设备节点，默认 /dev/video0")
    parser.add_argument("--size", default="1280x720", help="分辨率，如 1280x720")
    parser.add_argument("--fps", type=int, default=25, help="帧率")
    parser.add_argument("--bitrate", default="4M", help="视频码率")
    parser.add_argument("--transport", default="udp", choices=["udp", "tcp"], help="RTSP 传输协议")
    parser.add_argument("--list", action="store_true", help="仅列出 Windows 摄像头")
    # 解析后的命令行参数
    args = parser.parse_args()

    # FFmpeg 可执行路径
    ffmpeg = ensure_ffmpeg()
    # 当前操作系统名
    os_name = platform.system()
    print(f"操作系统: {os_name}")
    print(f"目标地址: {args.url}")
    print("提示: 请先启动 MediaMTX（默认监听 8554）。")

    if args.list:
        if os_name != "Windows":
            print("--list 仅适用于 Windows DirectShow。")
            return 0
        # index/name：设备序号与名称
        for index, name in enumerate(list_windows_devices(ffmpeg)):
            print(f"  [{index}] {name}")
        return 0

    if os_name == "Windows":
        # 最终使用的摄像头
        device = choose_windows_camera(ffmpeg, args.device)
    else:
        device = args.device or "/dev/video0"
        print(f"使用摄像头设备: {device}")

    # FFmpeg 推流命令
    command = build_command(
        ffmpeg,
        os_name,
        device,
        args.url,
        args.size,
        args.fps,
        args.bitrate,
        args.transport,
    )
    print("执行命令:", " ".join(command))
    try:
        return subprocess.call(command)
    except KeyboardInterrupt:
        print("\n已停止推流。")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
