"""图片轮播推流脚本的纯函数测试。"""

from __future__ import annotations

from tools.image_slideshow_pusher import (
    build_command,
    build_playlist,
    collect_images,
)


def test_collect_images_natural_sort_and_filter(tmp_path):
    """目录收集应过滤非图片文件，并按数字自然序排列（2 在 10 之前）。"""

    (tmp_path / "10-结尾.jpg").write_bytes(b"x")
    (tmp_path / "2-开始.png").write_bytes(b"x")
    (tmp_path / "ignore.txt").write_text("not an image")
    # 收集到的图片列表
    images = collect_images(tmp_path)
    # item：遍历到的图片
    assert [item.name for item in images] == ["2-开始.png", "10-结尾.jpg"]


def test_build_playlist_and_command(tmp_path):
    """播放列表包含版本头、每图时长；FFmpeg 命令含循环、缩放与正确的传输参数。"""

    # 待播放的图片列表
    images = []
    # 图片文件名
    for name in ("01.jpg", "02.png"):
        # 图片路径
        path = tmp_path / name
        path.write_bytes(b"x")
        images.append(path)
    # 播放列表路径
    playlist = tmp_path / "slides.ffconcat"
    build_playlist(images, 3.5, playlist)
    # 播放列表文本
    text = playlist.read_text(encoding="utf-8")
    assert "ffconcat version 1.0" in text
    assert "duration 3.500" in text
    assert "01.jpg" in text and "02.png" in text

    # FFmpeg 命令参数
    command = build_command(
        ffmpeg="ffmpeg",
        playlist=playlist,
        width=640,
        height=480,
        fps=15,
        bitrate="1M",
        preset="veryfast",
        rtsp_url="rtsp://127.0.0.1:8554/cam",
        transport="tcp",
    )
    assert "-stream_loop" in command
    assert "scale=640:480" in command[command.index("-vf") + 1]
    assert command[-2:] == ["tcp", "rtsp://127.0.0.1:8554/cam"]
