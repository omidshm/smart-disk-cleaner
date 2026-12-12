"""Atomic 1-by-1 image optimizer using fast C codecs (HEIC, WebP, AVIF, Optimized JPEG)."""

from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path
from typing import Any

import pillow_avif  # noqa: F401
import pillow_heif
from PIL import Image

from config import CleanerSettings
from core.catalog import CatalogDB
from core.image_analyzer import inspect_image
from core.logger import get_logger
from core.safety import copy_timestamps, dispose_original, resolve_staging_dir

pillow_heif.register_heif_opener()

QUALITY_MAP = {
    "near_original": {"heic": 78, "avif": 72, "webp": 90, "jpeg": 86},
    "space_saver": {"heic": 60, "avif": 54, "webp": 76, "jpeg": 74},
}


def _fast_ssim_rgb(img_a: Image.Image, img_b: Image.Image) -> float:
    """Compute a fast channel-averaged SSIM approximation on downsampled RGB buffers."""
    sample_size = (512, 512)
    a = img_a.convert("RGB")
    b = img_b.convert("RGB")
    if a.size != b.size:
        b = b.resize(a.size, Image.Resampling.LANCZOS)
    if a.width > 512 or a.height > 512:
        a = a.copy()
        b = b.copy()
        a.thumbnail(sample_size, Image.Resampling.BOX)
        b.thumbnail(sample_size, Image.Resampling.BOX)

    c1 = (0.01 * 255) ** 2
    c2 = (0.03 * 255) ** 2

    a_bytes = a.tobytes()
    b_bytes = b.tobytes()
    n_pixels = len(a_bytes) // 3
    if n_pixels == 0:
        return 1.0

    ssim_sum = 0.0
    for ch in range(3):
        vals_a = a_bytes[ch::3]
        vals_b = b_bytes[ch::3]
        mean_a = sum(vals_a) / n_pixels
        mean_b = sum(vals_b) / n_pixels
        var_a = sum((x - mean_a) ** 2 for x in vals_a) / n_pixels
        var_b = sum((y - mean_b) ** 2 for y in vals_b) / n_pixels
        cov_ab = sum((x - mean_a) * (y - mean_b) for x, y in zip(vals_a, vals_b)) / n_pixels
        num = (2 * mean_a * mean_b + c1) * (2 * cov_ab + c2)
        den = (mean_a ** 2 + mean_b ** 2 + c1) * (var_a + var_b + c2)
        ssim_sum += (num / den) if den > 0 else 1.0

    return round(ssim_sum / 3.0, 4)


def _pick_target_format(src_ext: str, has_alpha: bool, settings: CleanerSettings, override: str | None) -> str:
    if override and override != "auto":
        return override.lower().lstrip(".")
    if src_ext.lower() in (".png", ".tga") or has_alpha:
        return settings.image_graphic_format.lower().lstrip(".")
    return settings.image_photo_format.lower().lstrip(".")


def compress_single_image(
    file_id: int,
    db: CatalogDB,
    settings: CleanerSettings,
    format_override: str | None = None,
    profile_override: str | None = None,
) -> dict[str, Any]:
    """Compress, verify dimensions & SSIM, and atomically swap a single image file."""
    with db.connect() as conn:
        row = conn.execute(
            """
            SELECT f.*, v.root_path
            FROM files f
            JOIN volumes v ON v.volume_id = f.volume_id
            WHERE f.id = ?
            """,
            (file_id,),
        ).fetchone()

    if not row:
        return {"file_id": file_id, "status": "error", "reason": "File not found in catalog"}

    src_path = Path(row["root_path"]) / row["rel_path"]
    if not src_path.exists():
        return {"file_id": file_id, "status": "error", "reason": "Source image missing on disk"}

    src_stat = src_path.stat()
    src_size = src_stat.st_size
    profile = profile_override or settings.image_profile
    log = get_logger()
    log.info("[image] Compressing '%s' (profile=%s, override=%s)", src_path, profile, format_override or "auto")

    with Image.open(src_path) as src_img:
        if getattr(src_img, "is_animated", False) and getattr(src_img, "n_frames", 1) > 1:
            return {"file_id": file_id, "status": "skipped_animated", "reason": "Animated image skipped"}

        has_alpha = src_img.mode in ("RGBA", "LA", "PA") or ("transparency" in src_img.info)
        target_fmt = _pick_target_format(row["ext"], has_alpha, settings, format_override)
        target_ext = ".jpg" if target_fmt == "jpeg" else f".{target_fmt}"
        quality = QUALITY_MAP.get(profile, QUALITY_MAP["near_original"]).get(target_fmt, 80)

        exif_bytes = src_img.info.get("exif")
        icc_profile = src_img.info.get("icc_profile")

        work_img = src_img.copy()
        if profile == "space_saver" and max(work_img.size) > 2560:
            work_img.thumbnail((2560, 2560), Image.Resampling.LANCZOS)

        orig_dims = work_img.size
        staging_dir = resolve_staging_dir(src_path, settings)
        temp_out = staging_dir / f".__img_{uuid.uuid4().hex[:10]}{target_ext}"

        save_kwargs: dict[str, Any] = {"quality": quality}
        if exif_bytes:
            save_kwargs["exif"] = exif_bytes
        if icc_profile:
            save_kwargs["icc_profile"] = icc_profile

        if target_fmt == "heic":
            if work_img.mode not in ("RGB", "RGBA"):
                work_img = work_img.convert("RGBA" if has_alpha else "RGB")
            work_img.save(temp_out, format="HEIF", **save_kwargs)
        elif target_fmt == "avif":
            if work_img.mode not in ("RGB", "RGBA"):
                work_img = work_img.convert("RGBA" if has_alpha else "RGB")
            work_img.save(temp_out, format="AVIF", speed=6, **save_kwargs)
        elif target_fmt == "webp":
            if work_img.mode not in ("RGB", "RGBA"):
                work_img = work_img.convert("RGBA" if has_alpha else "RGB")
            # Use lossless=True for near-original PNG/graphics when quality >= 90 and small/medium size?
            # Actually method=4 with q=90 gives TinyPNG-like dramatic reduction while remaining near-original.
            work_img.save(temp_out, format="WEBP", method=4, **save_kwargs)
        else:  # jpeg
            if work_img.mode != "RGB":
                work_img = work_img.convert("RGB")
            work_img.save(temp_out, format="JPEG", optimize=True, progressive=True, **save_kwargs)

        if not temp_out.exists() or temp_out.stat().st_size == 0:
            temp_out.unlink(missing_ok=True)
            return {"file_id": file_id, "status": "error", "reason": "Encoded image write failed"}

        # Decode verification + SSIM quality gate
        with Image.open(temp_out) as out_img:
            out_img.load()
            if out_img.size != orig_dims:
                temp_out.unlink(missing_ok=True)
                return {"file_id": file_id, "status": "error", "reason": "Output dimension mismatch"}
            ssim_val = _fast_ssim_rgb(work_img, out_img)

    if profile == "near_original" and ssim_val < settings.image_min_ssim:
        temp_out.unlink(missing_ok=True)
        return {
            "file_id": file_id,
            "status": "rejected_quality",
            "reason": f"SSIM {ssim_val:.3f} below threshold {settings.image_min_ssim}",
        }

    new_size = temp_out.stat().st_size
    saved_bytes = src_size - new_size
    saved_pct = (saved_bytes / src_size * 100.0) if src_size > 0 else 0.0
    if saved_pct < settings.image_min_savings_pct or saved_bytes < min(settings.image_min_saved_bytes, src_size // 4):
        temp_out.unlink(missing_ok=True)
        with db.connect() as conn:
            conn.execute(
                "UPDATE files SET media_status = 'skipped_optimal', bloat_score = 0, est_saved_bytes = 0 WHERE id = ?",
                (file_id,),
            )
        return {
            "file_id": file_id,
            "status": "skipped_no_savings",
            "reason": f"Saved {saved_pct:.1f}% ({saved_bytes} B) below minimum gate",
        }

    copy_timestamps(src_stat, temp_out)
    final_path = src_path.with_suffix(target_ext)
    if final_path != src_path and final_path.exists():
        final_path = src_path.with_name(f"{src_path.stem}_opt{target_ext}")

    vol_root = Path(row["root_path"])
    try:
        new_rel = str(final_path.relative_to(vol_root))
    except ValueError:
        new_rel = row["rel_path"]

    dispose_original(
        src_path=src_path,
        volume_id=row["volume_id"],
        rel_path=row["rel_path"],
        settings=settings,
        db=db,
        action_type="encode_image",
        bytes_after=new_size,
        extra_details={
            "file_id": file_id,
            "category": row["category"],
            "target_format": target_fmt,
            "profile": profile,
            "ssim": ssim_val,
            "new_size": new_size,
            "final_path": str(final_path),
            "new_rel_path": new_rel,
            "orig_media_meta": row["media_meta"] or "{}",
        },
    )

    shutil.move(str(temp_out), str(final_path))
    copy_timestamps(src_stat, final_path)

    out_meta = inspect_image(final_path, new_size) or {}
    with db._write_lock, db.connect() as conn:
        conn.execute(
            """
            UPDATE files
            SET rel_path = ?,
                filename = ?,
                ext = ?,
                size = ?,
                partial_hash = NULL,
                full_hash = NULL,
                media_meta = ?,
                bloat_score = 0,
                est_saved_bytes = 0,
                media_status = 'encoded'
            WHERE id = ?
            """,
            (
                new_rel,
                final_path.name,
                final_path.suffix.lower(),
                new_size,
                json.dumps(out_meta),
                file_id,
            ),
        )

    log.info(
        "[image] Compressed '%s' -> '%s' (%s, SSIM=%.3f, saved %.1f%%)",
        src_path.name, final_path.name, target_fmt, ssim_val, saved_pct,
    )
    return {
        "file_id": file_id,
        "status": "encoded",
        "old_path": str(src_path),
        "new_path": str(final_path),
        "target_format": target_fmt,
        "bytes_before": src_size,
        "bytes_after": new_size,
        "bytes_saved": saved_bytes,
        "saved_pct": round(saved_pct, 1),
        "ssim": ssim_val,
    }
