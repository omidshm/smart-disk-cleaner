"""Fast Pillow-based image analyzer for detecting bloated phone photos, PNGs, and uncompressed images."""

from __future__ import annotations

import json
from pathlib import Path
from threading import Event
from typing import Any, Callable

import pillow_avif  # noqa: F401
import pillow_heif
from PIL import Image

from core.catalog import CatalogDB

pillow_heif.register_heif_opener()

UNCOMPRESSED_IMAGE_EXTS = frozenset({".bmp", ".tif", ".tiff", ".tga", ".ppm"})
MODERN_IMAGE_EXTS = frozenset({".avif", ".heic", ".heif", ".webp"})


def inspect_image(file_path: Path, file_size: int) -> dict[str, Any] | None:
    """Read image header metadata (width, height, alpha, exif, BPP) without full decode."""
    try:
        with Image.open(file_path) as img:
            if getattr(img, "is_animated", False) and getattr(img, "n_frames", 1) > 1:
                return {"animated": True, "width": img.width, "height": img.height, "format": img.format or ""}
            width, height = img.size
            if width <= 0 or height <= 0:
                return None
            mode = img.mode
            has_alpha = mode in ("RGBA", "LA", "PA") or ("transparency" in img.info)
            has_exif = bool(img.info.get("exif"))
            fmt = (img.format or file_path.suffix.lstrip(".")).upper()
            bpp = (file_size * 8.0) / max(1, width * height)
            return {
                "animated": False,
                "format": fmt,
                "mode": mode,
                "width": width,
                "height": height,
                "has_alpha": has_alpha,
                "has_exif": has_exif,
                "bpp": round(bpp, 3),
            }
    except Exception:
        return None


def score_image_bloat(meta: dict[str, Any], ext: str, file_size: int) -> tuple[float, int, str]:
    """Return (bloat_score 0-100, estimated_saved_bytes, status)."""
    if meta.get("animated"):
        return (0.0, 0, "skipped_optimal")

    low_ext = ext.lower()
    bpp = float(meta.get("bpp") or 0.0)
    pixels = int(meta["width"]) * int(meta["height"])

    if low_ext in UNCOMPRESSED_IMAGE_EXTS:
        score = min(100.0, 82.0 + min(18.0, bpp))
        return (round(score, 1), int(file_size * 0.85), "candidate")

    if low_ext == ".png":
        if file_size >= 200 * 1024 or bpp >= 1.8:
            score = min(96.0, 50.0 + min(45.0, bpp * 5.0))
            return (round(score, 1), int(file_size * 0.72), "candidate")
        return (0.0, 0, "skipped_optimal")

    if low_ext in (".jpg", ".jpeg"):
        # High-MP phone camera photos typically sit at 2.0-5.0 BPP; well-compressed is ~0.6-1.0 BPP
        if bpp >= 1.15 and file_size >= 300 * 1024 and pixels >= 400_000:
            ratio = min(0.68, max(0.35, 0.30 + (bpp - 1.1) * 0.12))
            score = min(95.0, 42.0 + bpp * 14.0)
            return (round(score, 1), int(file_size * ratio), "candidate")
        return (0.0, 0, "skipped_optimal")

    if low_ext in MODERN_IMAGE_EXTS:
        if bpp >= 2.6 and file_size >= 1_500_000:
            return (55.0, int(file_size * 0.40), "candidate")
        return (0.0, 0, "skipped_optimal")

    return (0.0, 0, "skipped_optimal")


def analyze_images_in_catalog(
    db: CatalogDB,
    volume_id: str | None = None,
    min_size_bytes: int = 200 * 1024,
    force_reprobe: bool = False,
    progress_cb: Callable[[dict], None] | None = None,
    cancel_event: Event | None = None,
) -> dict[str, int]:
    """Inspect pending images in catalog and score bloat / potential space savings."""
    vol_map = {v["volume_id"]: v for v in db.list_volumes()}
    where = "WHERE category = 'image' AND size >= ?"
    params: list[Any] = [min_size_bytes]
    if volume_id:
        where += " AND volume_id = ?"
        params.append(volume_id)
    if not force_reprobe:
        where += " AND media_status = 'pending'"

    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT id, volume_id, rel_path, ext, size FROM files {where} ORDER BY size DESC",
            params,
        ).fetchall()

    inspected = 0
    candidates = 0
    updates: list[tuple[str, float, int, str, int]] = []

    for idx, row in enumerate(rows):
        if cancel_event and cancel_event.is_set():
            break
        v = vol_map.get(row["volume_id"])
        if not v or not v["is_online"]:
            continue
        fp = Path(v["root_path"]) / row["rel_path"]
        if not fp.exists():
            continue

        meta = inspect_image(fp, int(row["size"]))
        if not meta:
            updates.append(("{}", 0.0, 0, "probe_failed", row["id"]))
        else:
            bloat, est_saved, status = score_image_bloat(meta, row["ext"], int(row["size"]))
            if status == "candidate":
                candidates += 1
            updates.append((json.dumps(meta), bloat, est_saved, status, row["id"]))
        inspected += 1

        if len(updates) >= 100:
            db.executemany_write(
                "UPDATE files SET media_meta = ?, bloat_score = ?, est_saved_bytes = ?, media_status = ? WHERE id = ?",
                updates,
            )
            updates.clear()
            if progress_cb:
                progress_cb({"phase": "probe_images", "done": idx + 1, "total": len(rows), "candidates": candidates})

    if updates:
        db.executemany_write(
            "UPDATE files SET media_meta = ?, bloat_score = ?, est_saved_bytes = ?, media_status = ? WHERE id = ?",
            updates,
        )

    return {"inspected": inspected, "candidates": candidates}


def query_image_candidates(
    db: CatalogDB,
    volume_id: str | None = None,
    status_filter: str = "candidate",
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Return paginated image candidates ordered by estimated bytes saved descending."""
    vol_map = {v["volume_id"]: v for v in db.list_volumes()}
    where = "WHERE category = 'image'"
    params: list[Any] = []
    if volume_id:
        where += " AND volume_id = ?"
        params.append(volume_id)
    if status_filter and status_filter != "all":
        where += " AND media_status = ?"
        params.append(status_filter)

    with db.connect() as conn:
        totals = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt,
                   COALESCE(SUM(size), 0) AS total_bytes,
                   COALESCE(SUM(est_saved_bytes), 0) AS total_est_saved
            FROM files {where}
            """,
            params,
        ).fetchone()
        rows = conn.execute(
            f"""
            SELECT id, volume_id, rel_path, filename, ext, size, mtime_ns,
                   media_meta, bloat_score, est_saved_bytes, media_status
            FROM files
            {where}
            ORDER BY est_saved_bytes DESC, bloat_score DESC, size DESC
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()

    items: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        v = vol_map.get(d["volume_id"], {})
        d["volume_label"] = v.get("label", d["volume_id"])
        d["root_path"] = v.get("root_path", "")
        d["is_online"] = bool(v.get("is_online", False))
        d["full_path"] = str(Path(d["root_path"]) / d["rel_path"]) if d["root_path"] else d["rel_path"]
        d["meta"] = json.loads(d.pop("media_meta", "{}") or "{}")
        items.append(d)

    return {
        "total_items": int(totals["cnt"]) if totals else 0,
        "total_bytes": int(totals["total_bytes"]) if totals else 0,
        "total_est_saved_bytes": int(totals["total_est_saved"]) if totals else 0,
        "items": items,
    }
