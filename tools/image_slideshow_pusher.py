"""循环播放图片并推 RTSP，用于替代摄像头画面。

拓扑
----
::

    图片目录
      → ffconcat 播放列表
      → FFmpeg（scale/pad/fps/libx264）
      → MediaMTX rtsp://127.0.0.1:8554/cam
      → 产品服务 rtsp:cam → 浏览器 WebRTC

为什么使用 ffconcat
-------------------
把每张图片写成一个 ``file`` + ``duration`` 条目，再使用
``-stream_loop -1`` 让 FFmpeg 无限循环整个播放列表。这样：
- 不需要为每张图片启动一个输入；
- 图片可以不同尺寸，由 scale/pad 统一到目标分辨率；
- 修改图片后脚本可以检测变化并重启推流。

示例
----
::

    python tools/image_slideshow_pusher.py \
        --images /var/lib/psp/slides \
        --rtsp-url rtsp://127.0.0.1:8554/cam \
        --width 1280 --height 720 --fps 25 --duration 5 --bitrate 4M

    # 临时验证 10 秒
    python tools/image_slideshow_pusher.py --images ./slides --run-seconds 10
"""

from __future__ import annotations

import argparse
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# 支持的图片后缀
SUPPORTED = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def natural_key(path: Path) -> list[tuple[int, object]]:
    """自然排序键：``2.jpg`` 排在 ``10.jpg`` 前面。

    参数:
        path: 待排序的图片路径，只取 ``name`` 部分参与比较。

    返回:
        混合了数字段与文本段的键列表，可直接传给 ``list.sort(key=...)``；
        数字段统一小写，避免大小写影响顺序。
    """

    # part：拆分出的数字/文本段
    return [
        (0, int(part)) if part.isdigit() else (1, part.lower())
        for part in re.split(r"(\d+)", path.name)
    ]


def collect_images(source: Path) -> list[Path]:
    """收集图片：source 可以是单张图片或目录。

    参数:
        source: 已展开 ``~`` 并解析为绝对路径的文件或目录。

    返回:
        按自然顺序排列的图片路径；目录下无受支持图片时返回空列表。

    异常:
        ``SystemExit``：路径不存在，或单文件后缀不在 ``SUPPORTED`` 中。
    """

    if source.is_file():
        if source.suffix.lower() not in SUPPORTED:
            raise SystemExit(f"不支持的图片格式: {source}")
        return [source]
    if not source.is_dir():
        raise SystemExit(f"图片目录不存在: {source}")
    # 目录中的候选图片
    images = [path for path in source.iterdir() if path.is_file() and path.suffix.lower() in SUPPORTED]
    images.sort(key=natural_key)
    return images


def ffconcat_quote(path: Path) -> str:
    """按 ffconcat 语法转义路径。

    ffconcat 使用单引号包裹含空格/特殊字符的路径；反斜杠和单引号需要转义，
    否则 Windows 路径或中文目录可能导致播放列表解析失败。

    参数:
        path: 任意图片路径。

    返回:
        已加单引号并完成反斜杠/单引号转义的字符串。
    """

    # 转义后的路径文本
    text = str(path).replace("\\", "\\\\").replace("'", "\\'")
    return f"'{text}'"


def build_playlist(images: list[Path], duration: float, target: Path) -> None:
    """生成 ffconcat 播放列表，每张图片显示 duration 秒。

    参数:
        images: 已排序的图片列表。
        duration: 每张图片停留秒数；小于 0.1 时按 0.1 处理，避免 FFmpeg 拒绝零时长。
        target: 输出文件路径，通常位于临时目录。

    副作用:
        覆盖写入 ``target``（UTF-8 编码）。
    """

    # 播放列表行集合
    lines = ["ffconcat version 1.0"]
    # image：遍历到的图片
    for image in images:
        lines.append(f"file {ffconcat_quote(image)}")
        lines.append(f"duration {max(0.1, duration):.3f}")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_command(
    *,
    ffmpeg: str,
    playlist: Path,
    width: int,
    height: int,
    fps: int,
    bitrate: str,
    preset: str,
    rtsp_url: str,
    transport: str,
) -> list[str]:
    """构造 FFmpeg 命令。

    关键参数：
    - ``-re``：按实时速度读取，避免图片瞬间推完；
    - ``-stream_loop -1``：无限循环 ffconcat 播放列表；
    - ``scale/pad``：保持比例并补黑边，适配固定分辨率；
    - ``fps``：统一输出帧率，保证 RTSP 时间戳连续；
    - ``-g fps*2``：每 2 秒一个关键帧，方便浏览器/录制定位；
    - ``-f rtsp -rtsp_transport tcp``：推送到本机 MediaMTX。

    参数:
        ffmpeg: FFmpeg 可执行文件路径。
        playlist: ffconcat 播放列表路径。
        width/height: 统一输出分辨率（不足部分补黑边）。
        fps: 输出帧率，需大于 0。
        bitrate: x264 目标码率字符串，例如 ``4M``。
        preset: x264 预设，低性能设备可用 ``ultrafast``。
        rtsp_url: MediaMTX 推流地址。
        transport: ``tcp`` 或 ``udp``。

    返回:
        可直接交给 ``subprocess.Popen`` 的参数列表（不含 shell 解析）。
    """

    # 依次缩放 → 补边 → 统一像素比 → 固定帧率 → yuv420p，保证下游解码器兼容。
    # 缩放补边与帧率滤镜
    video_filter = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,"
        f"setsar=1,fps={fps},format=yuv420p"
    )
    return [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "warning",
        "-nostdin",
        "-fflags",
        "+genpts",
        "-re",
        "-stream_loop",
        "-1",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(playlist),
        "-vf",
        video_filter,
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-tune",
        "zerolatency",
        "-g",
        str(max(1, fps * 2)),
        "-b:v",
        bitrate,
        "-an",
        "-f",
        "rtsp",
        "-rtsp_transport",
        transport,
        rtsp_url,
    ]


def signature(images: list[Path]) -> tuple[tuple[str, int, int], ...]:
    """计算图片集合的“内容指纹”，用于检测目录变化。

    使用 ``(路径, mtime_ns, size)`` 三元组而非文件内容哈希：轮询开销低，
    对“新增/删除/替换图片”足够敏感。

    参数:
        images: 待统计的图片路径列表。

    返回:
        不可变元组，可直接用 ``!=`` 比较两次快照。

    副作用:
        会对每个文件做一次 ``stat``；权限不足的文件被跳过而不是抛错。
    """

    # 文件指纹列表
    result = []
    # image：遍历到的图片
    for image in images:
        try:
            # 文件状态信息
            info = image.stat()
        except OSError:
            continue
        result.append((str(image), info.st_mtime_ns, info.st_size))
    return tuple(result)


def main(argv: list[str] | None = None) -> int:
    """解析参数、生成播放列表并守护 FFmpeg 推流进程。

    参数:
        argv: 参数列表；``None`` 时使用 ``sys.argv``。

    返回:
        0 表示正常退出（包括 ``--print-command`` 与 ``--run-seconds`` 到期）。

    副作用:
        创建临时目录、启动子进程 FFmpeg、注册 SIGINT/SIGTERM 处理器，
        退出时终止子进程并清理临时播放列表。
    """

    # 命令行解析器
    parser = argparse.ArgumentParser(description="循环图片并推 RTSP 流")
    parser.add_argument("--images", required=True, help="图片目录或单张图片")
    parser.add_argument("--rtsp-url", default="rtsp://127.0.0.1:8554/cam")
    parser.add_argument("--transport", choices=["tcp", "udp"], default="tcp")
    parser.add_argument("--duration", type=float, default=5.0, help="每张图片显示秒数")
    parser.add_argument("--fps", type=int, default=25)
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=720)
    parser.add_argument("--bitrate", default="4M")
    parser.add_argument("--preset", default="veryfast")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--watch", type=float, default=5.0, help="检测图片变化的间隔，0=不检测")
    parser.add_argument("--run-seconds", type=float, default=0.0, help="运行指定秒数后退出，0=永久")
    parser.add_argument("--print-command", action="store_true", help="只打印 ffmpeg 命令")
    # 解析后的命令行参数
    args = parser.parse_args(argv)

    # FFmpeg 可执行路径
    ffmpeg = shutil.which(args.ffmpeg) or args.ffmpeg
    # 收集到的图片列表
    images = collect_images(Path(args.images).expanduser().resolve())
    if not images:
        raise SystemExit(f"目录中没有图片: {args.images}")
    print(f"图片数量: {len(images)}")
    # image：待打印的图片
    for image in images:
        print(f"  - {image}")

    # 临时工作目录
    work_dir = Path(tempfile.mkdtemp(prefix="psp-slides-"))
    # 播放列表路径
    playlist = work_dir / "slides.ffconcat"
    build_playlist(images, args.duration, playlist)
    # FFmpeg 命令参数
    command = build_command(
        ffmpeg=ffmpeg,
        playlist=playlist,
        width=args.width,
        height=args.height,
        fps=max(1, args.fps),
        bitrate=args.bitrate,
        preset=args.preset,
        rtsp_url=args.rtsp_url,
        transport=args.transport,
    )
    if args.print_command:
        print(shlex.join(command))
        return 0

    # 停止信号标志
    stop = {"value": False}

    def _stop(_signum=None, _frame=None):
        """信号处理器：只置标志位，让主循环安全地清理子进程。"""

        stop["value"] = True

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    # 启动时间
    started = time.time()
    # 上次目录检测时间
    last_watch = 0.0
    # 当前图片集合指纹
    current_signature = signature(images)
    # FFmpeg 子进程
    proc: subprocess.Popen | None = None
    try:
        while not stop["value"]:
            # 1) ffmpeg 未启动或已退出：重建播放列表并重启
            if proc is None or proc.poll() is not None:
                if proc is not None:
                    print("ffmpeg 退出，3 秒后重启", file=sys.stderr)
                    time.sleep(3)
                build_playlist(images, args.duration, playlist)
                command = build_command(
                    ffmpeg=ffmpeg,
                    playlist=playlist,
                    width=args.width,
                    height=args.height,
                    fps=max(1, args.fps),
                    bitrate=args.bitrate,
                    preset=args.preset,
                    rtsp_url=args.rtsp_url,
                    transport=args.transport,
                )
                print("启动推流:", shlex.join(command))
                proc = subprocess.Popen(command)
            # 2) 可选：图片目录变化时平滑重启 ffmpeg（会短暂断流）
            if args.watch > 0 and time.time() - last_watch >= args.watch:
                last_watch = time.time()
                # 最新的图片列表
                images_now = collect_images(Path(args.images).expanduser().resolve())
                # 图片集合是否变化
                changed = signature(images_now) != current_signature
                if changed and images_now:
                    print("检测到图片变化，重启推流")
                    images = images_now
                    current_signature = signature(images)
                    if proc is not None and proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                    proc = None
            # 3) 临时运行模式：用于现场快速验证
            if args.run_seconds > 0 and time.time() - started >= args.run_seconds:
                break
            time.sleep(1)
    finally:
        # 4) 退出前确保 ffmpeg 和临时播放列表被清理
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        try:
            playlist.unlink(missing_ok=True)
            work_dir.rmdir()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
