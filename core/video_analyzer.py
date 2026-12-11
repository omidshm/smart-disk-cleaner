"""FFprobe-based video analyzer for detecting unencoded and bloated video files."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from threading import Event
from typing import Any, Callable

from core.catalog import CatalogDB

UNCOMPRESSED_OR_LEGACY_CODECS = frozenset({
    "rawvideo", "mjpeg", "prores", "dnxhd", "mpeg2video", "mpeg1video",
    "mpeg4", "msmpeg4v3", "msmpeg4v2", "wmv3", "wmv2", "vc1", "theora",
    "huffyuv", "ffv1", "utvideo", "dvvideo", "cinepak",
})

MODERN_CODECS = frozenset({"av1", "hevc", "h265", "vp9"})


def probe_video(file_path: Path) -> dict[str, Any] | None:
    """Inspect video/audio streams via ffprobe."""
    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(file_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        data = json.loads(proc.stdout)
    except Exception:
        return None

    streams = data.get("streams", [])
    fmt = data.get("format", {})
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not v_stream:
        return None
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    has_subtitles = any(s.get("codec_type") == "subtitle" for s in streams)

    width = int(v_stream.get("width") or 0)
    height = int(v_stream.get("height") or 0)
    if width <= 0 or height <= 0:
        return None

    duration = float(fmt.get("duration") or v_stream.get("duration") or 0.0)
    file_size = int(fmt.get("size") or file_path.stat().st_size)

    fps = 30.0
    rate_str = v_stream.get("avg_frame_rate") or v_stream.get("r_frame_rate") or "30/1"
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        try:
            n_val, d_val = float(num), float(den)
            if d_val > 0 and n_val > 0:
                fps = min(240.0, n_val / d_val)
        except ValueError:
            pass

    bitrate = int(v_stream.get("bit_rate") or fmt.get("bit_rate") or 0)
    if bitrate <= 0 and duration > 0:
        bitrate = int((file_size * 8) / duration)

    bpp = bitrate / max(1.0, width * height * max(fps, 1.0))

    return {
        "video_codec": str(v_stream.get("codec_name") or "").lower(),
        "pix_fmt": str(v_stream.get("pix_fmt") or "").lower(),
        "width": width,
        "height": height,
        "fps": round(fps, 2),
        "duration": round(duration, 2),
        "bitrate": bitrate,
        "bpp": round(bpp, 4),
        "audio_codec": str(a_stream.get("codec_name") or "").lower() if a_stream else "",
        "audio_bitrate": int(a_stream.get("bit_rate") or 0) if a_stream else 0,
        "has_subtitles": has_subtitles,
    }


def score_video_bloat(meta: dict[str, Any], file_size: int) -> tuple[float, int, str]:
    """Return (bloat_score 0-100, estimated_saved_bytes, status)."""
    codec = meta["video_codec"]
    bpp = meta["bpp"]
    bitrate = meta["bitrate"]
    pixels = meta["width"] * meta["height"]

    # Reference reasonable bitrate for modern delivery (~1080p = ~2.07M px)
    if codec in UNCOMPRESSED_OR_LEGACY_CODECS:
        score = min(100.0, 75.0 + min(25.0, bpp * 40.0))
        est_ratio = 0.72 if bpp > 0.2 else 0.55
        return (round(score, 1), int(file_size * est_ratio), "candidate")

    if codec in MODERN_CODECS:
        # Already HEVC/AV1/VP9: only flag if absurdly high bitrate
        if bpp > 0.16 or bitrate > 20_000_000:
            score = min(90.0, 45.0 + bpp * 100.0)
            return (round(score, 1), int(file_size * 0.40), "candidate")
        return (0.0, 0, "skipped_optimal")

    # H.264 or other intermediate codecs
    # Typical clean compressed H.264 is ~0.04-0.08 BPP; bloated camera/OBS is >0.10-0.50 BPP
    threshold_bitrate = 2_200_000 if pixels <= 1_000_000 else (4_500_000 if pixels <= 2_200_000 else 11_000_000)
    if bpp >= 0.085 or bitrate >= threshold_bitrate:
        ratio = min(0.70, max(0.30, 0.35 + (bpp - 0.08) * 1.2))
        score = min(98.0, 40.0 + bpp * 180.0 + (15.0 if bitrate > threshold_bitrate * 2 else 0.0))
        return (round(score, 1), int(file_size * ratio), "candidate")

    return (0.0, 0, "skipped_optimal")


def analyze_videos_in_catalog(
    db: CatalogDB,
    volume_id: str | None = None,
    min_size_bytes: int = 20 * 1024 * 1024,
    force_reprobe: bool = False,
    progress_cb: Callable[[dict], None] | None = None,
    cancel_event: Event | None = None,
) -> dict[str, int]:
    """Probe unanalyzed video files in catalog and compute bloat_score + est_saved_bytes."""
    vol_map = {v["volume_id"]: v for v in db.list_volumes()}
    where = "WHERE category = 'video' AND size >= ?"
    params: list[Any] = [min_size_bytes]
    if volume_id:
        where += " AND volume_id = ?"
        params.append(volume_id)
    if not force_reprobe:
        where += " AND media_status = 'pending'"

    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT id, volume_id, rel_path, size FROM files {where} ORDER BY size DESC",
            params,
        ).fetchall()

    probed = 0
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

        meta = probe_video(fp)
        if not meta:
            updates.append(("{}", 0.0, 0, "probe_failed", row["id"]))
        else:
            bloat, est_saved, status = score_video_bloat(meta, int(row["size"]))
            if status == "candidate":
                candidates += 1
            updates.append((json.dumps(meta), bloat, est_saved, status, row["id"]))
        probed += 1

        if len(updates) >= 25:
            db.executemany_write(
                "UPDATE files SET media_meta = ?, bloat_score = ?, est_saved_bytes = ?, media_status = ? WHERE id = ?",
                updates,
            )
            updates.clear()
            if progress_cb:
                progress_cb({"phase": "probe_videos", "done": idx + 1, "total": len(rows), "candidates": candidates})

    if updates:
        db.executemany_write(
            "UPDATE files SET media_meta = ?, bloat_score = ?, est_saved_bytes = ?, media_status = ? WHERE id = ?",
            updates,
        )

    return {"probed": probed, "candidates": candidates}


def query_video_candidates(
    db: CatalogDB,
    volume_id: str | None = None,
    status_filter: str = "candidate",
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Return paginated video candidates sorted by estimated space saved descending."""
    vol_map = {v["volume_id"]: v for v in db.list_volumes()}
    where = "WHERE category = 'video'"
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
