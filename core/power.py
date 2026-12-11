"""Shared multi-drive scan pipeline and safe Windows shutdown helpers."""

from __future__ import annotations

import os
import subprocess
from threading import Event
from typing import Any, Callable

from config import CleanerSettings
from core.catalog import CatalogDB
from core.duplicates import run_duplicate_hashing
from core.image_analyzer import analyze_images_in_catalog
from core.scanner import scan_directory
from core.trash_ranker import refresh_trash_scores
from core.video_analyzer import analyze_videos_in_catalog


def run_full_scan_pipeline(
    target_path: str,
    db: CatalogDB,
    settings: CleanerSettings,
    cross_drive: bool = True,
    probe_media: bool = True,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: Event | None = None,
) -> dict[str, Any]:
    """Execute scan -> duplicate hashing -> trash ranking -> media probing for one path."""
    cb = progress_cb or (lambda _patch: None)

    cb({"phase": "scanning", "message": f"Scanning {target_path}..."})
    stats = scan_directory(target_path, db, settings, progress_cb=cb, cancel_event=cancel_event)
    if cancel_event and cancel_event.is_set():
        return {"volume_id": stats.volume_id, "files_scanned": stats.files_scanned, "cancelled": True}

    cb({"phase": "hashing", "message": f"Computing duplicate hashes for {target_path}..."})
    dupe_stats = run_duplicate_hashing(
        db,
        settings,
        volume_id=stats.volume_id,
        cross_drive=cross_drive,
        progress_cb=cb,
        cancel_event=cancel_event,
    )
    if cancel_event and cancel_event.is_set():
        return {"volume_id": stats.volume_id, "files_scanned": stats.files_scanned, **dupe_stats, "cancelled": True}

    cb({"phase": "trash", "message": f"Ranking clutter & re-downloadable files on {target_path}..."})
    trash_count = refresh_trash_scores(db, settings, volume_id=stats.volume_id)

    vid_stats = {"probed": 0, "candidates": 0}
    img_stats = {"inspected": 0, "candidates": 0}
    if probe_media and not (cancel_event and cancel_event.is_set()):
        cb({"phase": "probe_images", "message": f"Inspecting images on {target_path}..."})
        img_stats = analyze_images_in_catalog(
            db, volume_id=stats.volume_id, progress_cb=cb, cancel_event=cancel_event,
        )
        if not (cancel_event and cancel_event.is_set()):
            cb({"phase": "probe_videos", "message": f"Probing videos on {target_path}..."})
            vid_stats = analyze_videos_in_catalog(
                db, volume_id=stats.volume_id, progress_cb=cb, cancel_event=cancel_event,
            )

    return {
        "volume_id": stats.volume_id,
        "label": stats.label,
        "files_scanned": stats.files_scanned,
        "total_bytes": stats.total_bytes,
        "trash_scored": trash_count,
        **dupe_stats,
        "images": img_stats,
        "videos": vid_stats,
        "cancelled": bool(cancel_event and cancel_event.is_set()),
    }


def schedule_windows_shutdown(delay_seconds: int = 60, dry_run: bool = False) -> tuple[bool, str]:
    """Schedule a clean Windows shutdown after a grace period so the user can abort if present."""
    delay = max(10, int(delay_seconds))
    if os.name != "nt":
        return (False, "Automatic shutdown is only supported on Windows")
    cmd = [
        "shutdown",
        "/s",
        "/t",
        str(delay),
        "/c",
        "Smart Disk Cleaner finished scanning all queued drives.",
    ]
    if dry_run:
        return (True, f"Dry-run: {' '.join(cmd)}")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode == 0:
        return (True, f"PC will shut down in {delay} seconds (use Abort Shutdown to cancel).")
    err = (proc.stderr or proc.stdout or "shutdown command failed").strip()
    return (False, err)


def abort_windows_shutdown(dry_run: bool = False) -> tuple[bool, str]:
    """Abort a pending scheduled Windows shutdown."""
    if os.name != "nt":
        return (False, "Not on Windows")
    cmd = ["shutdown", "/a"]
    if dry_run:
        return (True, "Dry-run: shutdown /a")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode == 0:
        return (True, "Scheduled shutdown cancelled.")
    err = (proc.stderr or proc.stdout or "No pending shutdown to abort").strip()
    return (False, err)
