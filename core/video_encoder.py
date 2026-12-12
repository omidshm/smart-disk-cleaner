"""Atomic 1-by-1 video encoder with AV1/HEVC profiles, staging, verification, and savings gates."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from threading import Event
from typing import Any, Callable

from config import CleanerSettings
from core.catalog import CatalogDB
from core.logger import get_logger
from core.safety import copy_timestamps, dispose_original, resolve_staging_dir
from core.video_analyzer import probe_video

MP4_SAFE_AUDIO = frozenset({"aac", "mp3", "ac3", "eac3", "opus", "alac", "flac"})
MKV_SAFE_AUDIO = frozenset({"aac", "mp3", "ac3", "eac3", "opus", "vorbis", "flac", "dts", "truehd"})
KNOWN_VIDEO_ENCODERS = ("av1_nvenc", "hevc_nvenc", "libsvtav1", "libx265")


def _build_encoded_output_path(src_path: Path, encoder: str, container: str) -> Path:
    """Build output path `<stem>.<encoder>.<container>` without clobbering unrelated files."""
    clean_encoder = re.sub(r"[^A-Za-z0-9_-]+", "_", encoder).strip("_") or "encoded"
    stem = src_path.stem
    for known in KNOWN_VIDEO_ENCODERS:
        tag = f".{known}"
        if stem.lower().endswith(tag):
            stem = stem[: -len(tag)]
            break

    candidate = src_path.with_name(f"{stem}.{clean_encoder}.{container}")
    if candidate != src_path and candidate.exists():
        candidate = src_path.with_name(f"{stem}_encoded.{clean_encoder}.{container}")
        while candidate != src_path and candidate.exists():
            candidate = src_path.with_name(f"{stem}_{uuid.uuid4().hex[:6]}.{clean_encoder}.{container}")
    return candidate


def _build_video_args(encoder: str, profile: str, meta: dict[str, Any]) -> list[str]:
    """Return FFmpeg video codec flags for the selected encoder and quality profile."""
    is_space_saver = profile == "space_saver"
    vf_parts: list[str] = []

    w = int(meta.get("width") or 0)
    h = int(meta.get("height") or 0)
    if is_space_saver and h > 1080:
        vf_parts.append("scale=-2:1080")
    elif (w % 2 != 0) or (h % 2 != 0):
        vf_parts.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")

    args: list[str] = []
    if vf_parts:
        args.extend(["-vf", ",".join(vf_parts)])

    if encoder == "av1_nvenc":
        cq = "37" if is_space_saver else "28"
        args.extend([
            "-c:v", "av1_nvenc",
            "-preset", "p7",
            "-tune", "hq",
            "-rc", "vbr",
            "-cq", cq,
            "-b:v", "0",
            "-spatial-aq", "1",
            "-temporal-aq", "1",
            "-pix_fmt", "p010le",
        ])
    elif encoder == "hevc_nvenc":
        cq = "33" if is_space_saver else "25"
        args.extend([
            "-c:v", "hevc_nvenc",
            "-preset", "p7",
            "-tune", "hq",
            "-rc", "vbr",
            "-cq", cq,
            "-b:v", "0",
            "-spatial-aq", "1",
            "-temporal-aq", "1",
            "-pix_fmt", "p010le",
        ])
    elif encoder == "libsvtav1":
        crf = "38" if is_space_saver else "28"
        preset = "7" if is_space_saver else "6"
        args.extend([
            "-c:v", "libsvtav1",
            "-preset", preset,
            "-crf", crf,
            "-pix_fmt", "yuv420p10le",
        ])
    else:  # libx265 fallback
        crf = "30" if is_space_saver else "23"
        args.extend([
            "-c:v", "libx265",
            "-preset", "medium",
            "-crf", crf,
            "-pix_fmt", "yuv420p10le",
        ])
    return args


def _build_audio_args(profile: str, container: str, meta: dict[str, Any]) -> list[str]:
    audio_codec = str(meta.get("audio_codec") or "").lower()
    if not audio_codec:
        return ["-an"]

    audio_bitrate = int(meta.get("audio_bitrate") or 0)
    is_space_saver = profile == "space_saver"
    is_raw_audio = audio_codec.startswith("pcm_") or audio_codec in ("wavpack", "adpcm_ms")

    if not is_space_saver and not is_raw_audio:
        compatible = MP4_SAFE_AUDIO if container == "mp4" else MKV_SAFE_AUDIO
        if audio_codec in compatible:
            return ["-c:a", "copy"]

    if is_space_saver and not is_raw_audio and 0 < audio_bitrate <= 128_000:
        compatible = MP4_SAFE_AUDIO if container == "mp4" else MKV_SAFE_AUDIO
        if audio_codec in compatible:
            return ["-c:a", "copy"]

    target_bitrate = "96k" if is_space_saver else "160k"
    if container == "mkv":
        return ["-c:a", "libopus", "-b:a", target_bitrate]
    return ["-c:a", "aac", "-b:a", target_bitrate]


def _check_vmaf_sample(orig_path: Path, enc_path: Path, duration: float) -> float | None:
    """Compute fast sampled VMAF score near the middle of the video."""
    if duration < 3.0:
        seek_sec = 0.0
        clip_len = max(1.0, duration)
    else:
        seek_sec = max(0.0, duration * 0.45)
        clip_len = min(3.0, duration - seek_sec)

    cmd = [
        "ffmpeg", "-v", "error",
        "-ss", f"{seek_sec:.2f}", "-t", f"{clip_len:.2f}", "-i", str(enc_path),
        "-ss", f"{seek_sec:.2f}", "-t", f"{clip_len:.2f}", "-i", str(orig_path),
        "-lavfi", "[0:v]setpts=PTS-STARTPTS[dist];[1:v]setpts=PTS-STARTPTS[ref];[dist][ref]libvmaf=n_threads=4",
        "-f", "null", "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        match = re.search(r"VMAF score:\s*([0-9]+(?:\.[0-9]+)?)", proc.stderr + proc.stdout)
        return float(match.group(1)) if match else None
    except Exception:
        return None


def encode_single_video(
    file_id: int,
    db: CatalogDB,
    settings: CleanerSettings,
    encoder_override: str | None = None,
    profile_override: str | None = None,
    container_override: str | None = None,
    progress_cb: Callable[[dict], None] | None = None,
    cancel_event: Event | None = None,
) -> dict[str, Any]:
    """Encode, verify, and atomically replace a single video file."""
    with db.connect() as conn:
        row = conn.execute(
            """
            SELECT f.*, v.root_path, v.label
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
        return {"file_id": file_id, "status": "error", "reason": "Source file missing on disk"}

    meta = json.loads(row["media_meta"] or "{}")
    if not meta:
        meta = probe_video(src_path) or {}
        if not meta:
            return {"file_id": file_id, "status": "error", "reason": "ffprobe failed on source"}

    encoder = encoder_override or settings.video_encoder
    profile = profile_override or settings.video_profile
    container = (container_override or settings.video_container).lower().lstrip(".")
    # Use mkv automatically if subtitles exist so bitmap/ASS subtitles copy losslessly
    if container == "mp4" and meta.get("has_subtitles"):
        container = "mkv"

    src_stat = src_path.stat()
    src_size = src_stat.st_size
    staging_dir = resolve_staging_dir(src_path, settings)
    temp_out = staging_dir / f".__enc_{uuid.uuid4().hex[:10]}.{container}"

    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src_path),
        "-map", "0:v:0",
        "-map", "0:a?",
        "-map_metadata", "0",
    ]
    if container == "mkv":
        cmd.extend(["-map", "0:s?", "-c:s", "copy"])

    cmd.extend(_build_video_args(encoder, profile, meta))
    cmd.extend(_build_audio_args(profile, container, meta))
    if container == "mp4":
        cmd.extend(["-movflags", "+faststart"])
    cmd.extend(["-progress", "pipe:1", "-nostats", str(temp_out)])

    duration_s = float(meta.get("duration") or 0.0)
    log = get_logger()
    log.info("[video] Encoding '%s' -> %s (%s, .%s)", src_path, encoder, profile, container)
    log.debug("[video] FFmpeg cmd: %s", " ".join(cmd))

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    last_logged_pct = -10.0
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if cancel_event and cancel_event.is_set():
                proc.terminate()
                proc.wait(timeout=5)
                temp_out.unlink(missing_ok=True)
                log.info("[video] Cancelled encoding '%s'", row["filename"])
                return {"file_id": file_id, "status": "cancelled"}
            if line.startswith("out_time_us=") and duration_s > 0:
                try:
                    us = int(line.split("=", 1)[1].strip())
                    pct = min(99.0, max(0.0, (us / 1_000_000.0) / duration_s * 100.0))
                    if pct - last_logged_pct >= 20.0:
                        log.debug("[video] %s: %.0f%%", row["filename"], pct)
                        last_logged_pct = pct
                    if progress_cb:
                        progress_cb({
                            "phase": "encoding_video",
                            "file_id": file_id,
                            "filename": row["filename"],
                            "item_percent": round(pct, 1),
                        })
                except ValueError:
                    pass
        _, stderr_txt = proc.communicate()
    except Exception as exc:
        proc.kill()
        temp_out.unlink(missing_ok=True)
        log.error("[video] Exception encoding '%s': %s", row["filename"], exc)
        return {"file_id": file_id, "status": "error", "reason": str(exc)}

    if proc.returncode != 0 or not temp_out.exists() or temp_out.stat().st_size == 0:
        temp_out.unlink(missing_ok=True)
        err_msg = stderr_txt.strip() or f"FFmpeg exited with code {proc.returncode}"
        log.error("[video] Failed '%s': %s", row["filename"], err_msg)
        return {"file_id": file_id, "status": "error", "reason": err_msg}

    # Integrity verification via ffprobe
    out_meta = probe_video(temp_out)
    if not out_meta:
        temp_out.unlink(missing_ok=True)
        return {"file_id": file_id, "status": "error", "reason": "Encoded output failed ffprobe verification"}

    out_dur = float(out_meta.get("duration") or 0.0)
    if duration_s > 0 and abs(out_dur - duration_s) > max(2.0, duration_s * 0.03):
        temp_out.unlink(missing_ok=True)
        return {
            "file_id": file_id,
            "status": "error",
            "reason": f"Duration mismatch ({out_dur:.1f}s vs {duration_s:.1f}s)",
        }

    # Optional VMAF quality gate
    vmaf_score = None
    if settings.video_verify_vmaf:
        vmaf_score = _check_vmaf_sample(src_path, temp_out, duration_s)
        if vmaf_score is not None and vmaf_score < settings.video_min_vmaf:
            temp_out.unlink(missing_ok=True)
            return {
                "file_id": file_id,
                "status": "rejected_quality",
                "reason": f"VMAF {vmaf_score:.1f} below threshold {settings.video_min_vmaf}",
            }

    # Savings gate
    new_size = temp_out.stat().st_size
    saved_bytes = src_size - new_size
    saved_pct = (saved_bytes / src_size * 100.0) if src_size > 0 else 0.0
    if saved_pct < settings.video_min_savings_pct or saved_bytes <= 0:
        temp_out.unlink(missing_ok=True)
        with db.connect() as conn:
            conn.execute(
                "UPDATE files SET media_status = 'skipped_optimal', bloat_score = 0, est_saved_bytes = 0 WHERE id = ?",
                (file_id,),
            )
        return {
            "file_id": file_id,
            "status": "skipped_no_savings",
            "reason": f"Saved {saved_pct:.1f}% (below {settings.video_min_savings_pct}% minimum)",
        }

    # Preserve timestamps and perform atomic swap
    copy_timestamps(src_stat, temp_out)
    final_path = _build_encoded_output_path(src_path, encoder, container)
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
        action_type="encode_video",
        bytes_after=new_size,
        extra_details={
            "file_id": file_id,
            "category": row["category"],
            "encoder": encoder,
            "profile": profile,
            "container": container,
            "vmaf": vmaf_score,
            "new_size": new_size,
            "final_path": str(final_path),
            "new_rel_path": new_rel,
            "orig_media_meta": row["media_meta"] or "{}",
        },
    )

    shutil.move(str(temp_out), str(final_path))
    copy_timestamps(src_stat, final_path)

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
        "[video] Encoded '%s' -> '%s' (saved %.1f%%, %d -> %d B)",
        src_path.name, final_path.name, saved_pct, src_size, new_size,
    )
    return {
        "file_id": file_id,
        "status": "encoded",
        "old_path": str(src_path),
        "new_path": str(final_path),
        "bytes_before": src_size,
        "bytes_after": new_size,
        "bytes_saved": saved_bytes,
        "saved_pct": round(saved_pct, 1),
        "vmaf": vmaf_score,
    }
