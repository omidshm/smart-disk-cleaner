"""Fast, resumable directory scanner for multi-TB Windows HDDs."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Callable

from config import (
    ARCHIVE_EXTENSIONS,
    AUDIO_EXTENSIONS,
    DOCUMENT_EXTENSIONS,
    IMAGE_EXTENSIONS,
    INSTALLER_EXTENSIONS,
    JUNK_EXTENSIONS,
    JUNK_FILENAMES,
    RAW_IMAGE_EXTENSIONS,
    SYSTEM_EXCLUDED_DIRS,
    VIDEO_EXTENSIONS,
    CleanerSettings,
)
from core.catalog import CatalogDB, VolumeInfo, get_volume_info
from core.logger import get_logger

FILE_ATTRIBUTE_REPARSE_POINT = 0x0400


def classify_extension(filename: str, ext: str) -> str:
    low_name = filename.lower()
    low_ext = ext.lower()
    if low_name in JUNK_FILENAMES or low_name.startswith("~$") or low_ext in JUNK_EXTENSIONS:
        return "junk"
    if low_ext in VIDEO_EXTENSIONS:
        return "video"
    if low_ext in RAW_IMAGE_EXTENSIONS:
        return "raw_image"
    if low_ext in IMAGE_EXTENSIONS:
        return "image"
    if low_ext in INSTALLER_EXTENSIONS:
        return "installer"
    if low_ext in ARCHIVE_EXTENSIONS:
        return "archive"
    if low_ext in DOCUMENT_EXTENSIONS:
        return "document"
    if low_ext in AUDIO_EXTENSIONS:
        return "audio"
    return "other"


@dataclass
class ScanStats:
    volume_id: str
    label: str
    scan_root: str
    files_scanned: int
    total_bytes: int
    pruned_missing: int
    cancelled: bool = False


def _is_protected_or_excluded(path: Path, protected_roots: list[Path]) -> bool:
    name_low = path.name.lower()
    if name_low in SYSTEM_EXCLUDED_DIRS:
        return True
    try:
        resolved = path.resolve()
        for p in protected_roots:
            if resolved == p or p in resolved.parents:
                return True
    except OSError:
        pass
    return False


def _is_reparse_point(entry: os.DirEntry[str]) -> bool:
    try:
        st = entry.stat(follow_symlinks=False)
        if stat.S_ISLNK(st.st_mode):
            return True
        attrs = getattr(st, "st_file_attributes", 0)
        return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)
    except OSError:
        return True


def scan_directory(
    target_dir: str | Path,
    db: CatalogDB,
    settings: CleanerSettings,
    progress_cb: Callable[[dict], None] | None = None,
    cancel_event: Event | None = None,
    volume_override: VolumeInfo | None = None,
) -> ScanStats:
    """Walk target_dir using os.scandir and upsert file metadata into the central SQLite catalog."""
    root_target = Path(target_dir).resolve()
    if not root_target.exists() or not root_target.is_dir():
        raise FileNotFoundError(f"Target directory does not exist: {root_target}")

    vol = volume_override or get_volume_info(root_target)
    log = get_logger()
    log.info("[scan] Starting '%s' (vol=%s, label=%s, physical_disk=%s)", root_target, vol.volume_id, vol.label, vol.physical_disk)
    db.upsert_volume(vol)
    vol_root = Path(vol.root_path).resolve()

    try:
        scan_prefix_rel = str(root_target.relative_to(vol_root))
        if scan_prefix_rel == ".":
            scan_prefix_rel = ""
    except ValueError:
        scan_prefix_rel = ""

    protected_roots = [Path(p).resolve() for p in settings.protected_paths if p]
    scan_id = db.start_scan(vol.volume_id, str(root_target))

    batch: list[tuple] = []
    files_scanned = 0
    total_bytes = 0
    cancelled = False

    stack: list[Path] = [root_target]

    while stack:
        if cancel_event and cancel_event.is_set():
            cancelled = True
            break

        current_dir = stack.pop()
        try:
            with os.scandir(current_dir) as it:
                entries = list(it)
        except (PermissionError, OSError):
            continue

        dir_names_low = {e.name.lower() for e in entries if e.is_dir(follow_symlinks=False)}

        for entry in entries:
            if cancel_event and cancel_event.is_set():
                cancelled = True
                break

            if _is_reparse_point(entry):
                continue

            entry_path = Path(entry.path)
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue

            if is_dir:
                if not _is_protected_or_excluded(entry_path, protected_roots):
                    stack.append(entry_path)
                continue

            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue

            ext = entry_path.suffix.lower()
            category = classify_extension(entry.name, ext)
            has_extracted_sibling = 0
            if category == "archive":
                stem_low = entry_path.stem.lower()
                if stem_low.endswith(".tar"):
                    stem_low = stem_low[:-4]
                if stem_low in dir_names_low:
                    has_extracted_sibling = 1

            try:
                rel_path = str(entry_path.relative_to(vol_root))
            except ValueError:
                rel_path = str(entry_path)
            parent_rel = str(Path(rel_path).parent)
            if parent_rel == ".":
                parent_rel = ""

            batch.append((
                vol.volume_id,
                rel_path,
                parent_rel,
                entry.name,
                ext,
                category,
                int(st.st_size),
                int(st.st_mtime_ns),
                int(st.st_ctime_ns),
                int(st.st_atime_ns),
                has_extracted_sibling,
                scan_id,
            ))

            files_scanned += 1
            total_bytes += int(st.st_size)

            if len(batch) >= 1000:
                db.upsert_file_batch(batch)
                batch.clear()
                if progress_cb:
                    progress_cb({
                        "phase": "scanning",
                        "files_scanned": files_scanned,
                        "total_bytes": total_bytes,
                        "current_dir": str(current_dir),
                    })

    if batch:
        db.upsert_file_batch(batch)
        batch.clear()

    pruned = 0
    if not cancelled:
        pruned = db.prune_missing_in_scan(vol.volume_id, scan_prefix_rel, scan_id)
        db.finish_scan(scan_id, files_scanned, total_bytes, status="completed")
        log.info("[scan] Completed '%s': %d files (%d bytes), pruned %d missing", root_target, files_scanned, total_bytes, pruned)
    else:
        db.finish_scan(scan_id, files_scanned, total_bytes, status="cancelled")
        log.info("[scan] Cancelled '%s' after %d files", root_target, files_scanned)

    if progress_cb:
        progress_cb({
            "phase": "done" if not cancelled else "cancelled",
            "files_scanned": files_scanned,
            "total_bytes": total_bytes,
            "pruned_missing": pruned,
        })

    return ScanStats(
        volume_id=vol.volume_id,
        label=vol.label,
        scan_root=str(root_target),
        files_scanned=files_scanned,
        total_bytes=total_bytes,
        pruned_missing=pruned,
        cancelled=cancelled,
    )
