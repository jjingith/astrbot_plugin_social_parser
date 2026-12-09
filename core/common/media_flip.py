"""媒体上下翻转工具。

用于 X 等平台的「敏感内容」发送前处理：把图片/视频整体上下翻转。

约定：所有函数失败时只返回 False 并记录日志，不抛异常，调用方按原样发送，
不能因为翻转失败而让整条解析链路中断。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from astrbot.api import logger

# 视频重编码超时（秒）。超时后按原样发送，避免卡住整个解析流程。
FLIP_TIMEOUT_SEC = 180

VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".flv"}
SKIP_IMAGE_FORMATS = {"GIF"}  # 逐帧翻转会破坏动图结构


def flip_image_vertical_sync(path: str | Path) -> bool:
    """把图片上下翻转（就地覆盖原文件）。"""
    target = Path(path)
    try:
        from PIL import Image as PILImage
    except Exception as exc:  # pragma: no cover - 环境缺 Pillow
        logger.warning("⚠️ 缺少 Pillow，无法翻转图片: %s", exc)
        return False
    try:
        with PILImage.open(target) as img:
            fmt = (img.format or "JPEG").upper()
            if fmt in SKIP_IMAGE_FORMATS:
                logger.warning("⚠️ 动图不翻转，按原样发送: %s", target.name)
                return False
            flipped = img.transpose(PILImage.Transpose.FLIP_TOP_BOTTOM)
            save_kwargs: dict[str, object] = {}
            if fmt in {"JPEG", "JPG"}:
                save_kwargs = {"quality": 92, "subsampling": 0}
            flipped.save(target, format=fmt, **save_kwargs)
        return True
    except Exception as exc:
        logger.warning("⚠️ 图片翻转失败 %s: %s", target.name, exc)
        return False


def flip_video_vertical_sync(
    path: str | Path, ffmpeg_path: str | None = None
) -> bool:
    """用 ffmpeg vflip 把视频上下翻转（就地覆盖原文件）。

    上下翻转无法通过容器元数据无损实现，只能重编码视频轨；音频轨直接复制。
    """
    target = Path(path)
    ffmpeg = ffmpeg_path or shutil.which("ffmpeg")
    if not ffmpeg:
        logger.warning("⚠️ 未找到 ffmpeg，无法翻转视频: %s", target.name)
        return False
    tmp_path = target.with_name(f"{target.stem}_flip{target.suffix}")
    cmd = [
        ffmpeg, "-y", "-loglevel", "error",
        "-i", str(target),
        "-vf", "vflip",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-pix_fmt", "yuv420p",
        "-c:a", "copy",
        str(tmp_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=FLIP_TIMEOUT_SEC)
    except Exception as exc:
        logger.warning("⚠️ 视频翻转失败 %s: %s", target.name, exc)
        tmp_path.unlink(missing_ok=True)
        return False
    if proc.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
        detail = (proc.stderr or b"").decode("utf-8", "ignore")[:200]
        logger.warning("⚠️ 视频翻转失败 %s: %s", target.name, detail)
        tmp_path.unlink(missing_ok=True)
        return False
    try:
        tmp_path.replace(target)
    except Exception as exc:
        logger.warning("⚠️ 视频翻转结果替换失败 %s: %s", target.name, exc)
        tmp_path.unlink(missing_ok=True)
        return False
    return True


def flip_media_vertical_sync(
    path: str | Path, ffmpeg_path: str | None = None
) -> bool:
    """按扩展名自动分流：视频走 ffmpeg，其余按图片处理。"""
    target = Path(path)
    if target.suffix.lower() in VIDEO_SUFFIXES:
        return flip_video_vertical_sync(target, ffmpeg_path)
    return flip_image_vertical_sync(target)
