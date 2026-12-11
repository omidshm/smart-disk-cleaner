"""SSD-cached thumbnail generator for smooth UI scrolling without hammering HDDs."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pillow_avif  # noqa: F401
import pillow_heif
from PIL import Image, ImageOps

from config import THUMB_CACHE_DIR

pillow_heif.register_heif_opener()


def get_or_create_thumb(file_id: int, mtime_ns: int, src_path: Path, category: str) -> Path | None:
    """Return path to a small WebP thumbnail cached on local SSD, generating lazily if absent."""
    THUMB_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    thumb_path = THUMB_CACHE_DIR / f"{file_id}_{mtime_ns}.webp"
    if thumb_path.exists() and thumb_path.stat().st_size > 0:
        return thumb_path

    if not src_path.exists():
        return None

    try:
        if category == "image":
            with Image.open(src_path) as img:
                img = ImageOps.exif_transpose(img)
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGB")
                img.thumbnail((200, 200), Image.Resampling.BILINEAR)
                img.save(thumb_path, format="WEBP", quality=75, method=2)
            return thumb_path if thumb_path.exists() else None

        if category == "video":
            cmd = [
                "ffmpeg", "-y", "-v", "error",
                "-ss", "1.5",
                "-i", str(src_path),
                "-frames:v", "1",
                "-vf", "scale=240:-2",
                "-c:v", "libwebp",
                "-quality", "72",
                str(thumb_path),
            ]
            proc = subprocess.run(cmd, capture_output=True, timeout=12)
            if proc.returncode == 0 and thumb_path.exists() and thumb_path.stat().st_size > 0:
                return thumb_path
            # Retry at 0s for very short clips
            cmd[5] = "0"
            proc = subprocess.run(cmd, capture_output=True, timeout=12)
            if proc.returncode == 0 and thumb_path.exists() and thumb_path.stat().st_size > 0:
                return thumb_path
    except Exception:
        thumb_path.unlink(missing_ok=True)
    return None
