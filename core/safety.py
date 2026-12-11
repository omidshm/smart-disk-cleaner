"""Shared safe file operations: quarantine, rolling buffer, strict swap, hardlink, and staging."""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path

from config import QUARANTINE_DIR_NAME, CleanerSettings
from core.catalog import CatalogDB, get_volume_info


def get_quarantine_root(
    path_on_drive: Path,
    db: CatalogDB | None = None,
    volume_id: str | None = None,
) -> Path:
    if db is not None and volume_id:
        with db.connect() as conn:
            row = conn.execute(
                "SELECT root_path FROM volumes WHERE volume_id = ?", (volume_id,)
            ).fetchone()
        if row and row["root_path"]:
            return Path(row["root_path"]) / QUARANTINE_DIR_NAME
    vol = get_volume_info(path_on_drive)
    return Path(vol.root_path) / QUARANTINE_DIR_NAME


def get_quarantine_usage_bytes(quarantine_root: Path) -> int:
    if not quarantine_root.exists():
        return 0
    total = 0
    for root, _, files in os.walk(quarantine_root):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


def purge_oldest_quarantine(quarantine_root: Path, bytes_needed_free: int) -> int:
    """Delete oldest quarantined files until usage drops by at least bytes_needed_free."""
    if not quarantine_root.exists():
        return 0
    entries: list[tuple[float, int, Path]] = []
    for root, _, files in os.walk(quarantine_root):
        for name in files:
            fp = Path(root) / name
            try:
                st = fp.stat()
                entries.append((st.st_mtime, st.st_size, fp))
            except OSError:
                pass
    entries.sort(key=lambda x: x[0])
    freed = 0
    for _, size, fp in entries:
        if freed >= bytes_needed_free:
            break
        try:
            fp.unlink()
            freed += size
        except OSError:
            pass
    # Clean empty subdirectories inside quarantine
    for root, dirs, files in os.walk(quarantine_root, topdown=False):
        p = Path(root)
        if p == quarantine_root:
            continue
        if not dirs and not files:
            try:
                p.rmdir()
            except OSError:
                pass
    return freed


def resolve_staging_dir(target_file: Path, settings: CleanerSettings) -> Path:
    """Choose a staging directory, preferring cross-drive staging when configured or target drive is tight."""
    if settings.staging_dir:
        p = Path(settings.staging_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p

    # If target drive has < 25 GB free, stage in local user temp on system drive if it has more space
    try:
        target_free = shutil.disk_usage(target_file.parent).free
        sys_temp = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "SmartDiskCleaner" / "staging"
        sys_temp.parent.mkdir(parents=True, exist_ok=True)
        sys_free = shutil.disk_usage(sys_temp.parent).free
        if target_free < 25 * 1024**3 and sys_free > target_free:
            sys_temp.mkdir(parents=True, exist_ok=True)
            return sys_temp
    except OSError:
        pass

    return target_file.parent


def dispose_original(
    src_path: Path,
    volume_id: str,
    rel_path: str,
    settings: CleanerSettings,
    db: CatalogDB,
    action_type: str = "quarantine",
    extra_details: dict | None = None,
) -> tuple[str, str]:
    """Safely remove or quarantine a file according to safety_mode and rolling buffer limit.

    Returns (final_status, destination_path_str).
    """
    src_size = src_path.stat().st_size if src_path.exists() else 0

    if settings.safety_mode == "strict":
        src_path.unlink()
        db.log_action(
            action_type=f"{action_type}_strict_delete",
            volume_id=volume_id,
            source_path=str(src_path),
            dest_path="",
            bytes_before=src_size,
            bytes_after=0,
            details=extra_details,
        )
        return ("deleted", "")

    q_root = get_quarantine_root(src_path, db=db, volume_id=volume_id)
    q_root.mkdir(parents=True, exist_ok=True)

    if settings.safety_mode == "rolling":
        limit_bytes = int(max(0.5, settings.quarantine_buffer_gb) * 1024**3)
        current_usage = get_quarantine_usage_bytes(q_root)
        if current_usage + src_size > limit_bytes:
            # Flush enough oldest items so we stay under the rolling buffer limit
            need_to_free = (current_usage + src_size) - limit_bytes
            purge_oldest_quarantine(q_root, need_to_free)

    dest = q_root / rel_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest = dest.with_name(f"{dest.stem}_{uuid.uuid4().hex[:8]}{dest.suffix}")

    shutil.move(str(src_path), str(dest))
    db.log_action(
        action_type=action_type,
        volume_id=volume_id,
        source_path=str(src_path),
        dest_path=str(dest),
        bytes_before=src_size,
        bytes_after=0,
        details=extra_details,
    )
    return ("quarantined", str(dest))


def replace_with_hardlink(dup_path: Path, keeper_path: Path, volume_id: str, db: CatalogDB) -> bool:
    """Replace duplicate on same NTFS volume with a hardlink pointing to keeper_path."""
    if not dup_path.exists() or not keeper_path.exists():
        return False
    if dup_path.resolve() == keeper_path.resolve():
        return False
    dup_size = dup_path.stat().st_size
    backup_tmp = dup_path.with_name(f".__hl_tmp_{uuid.uuid4().hex[:8]}_{dup_path.name}")
    os.replace(dup_path, backup_tmp)
    try:
        os.link(keeper_path, dup_path)
        backup_tmp.unlink()
        db.log_action(
            action_type="hardlink",
            volume_id=volume_id,
            source_path=str(dup_path),
            dest_path=str(keeper_path),
            bytes_before=dup_size,
            bytes_after=0,
        )
        return True
    except Exception:
        # Rollback safely if cross-volume or link limit hit
        if not dup_path.exists() and backup_tmp.exists():
            os.replace(backup_tmp, dup_path)
        raise


def copy_timestamps(src_stat: os.stat_result, dst_path: Path) -> None:
    """Preserve modified/access timestamps from source file onto encoded replacement."""
    try:
        os.utime(dst_path, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))
    except OSError:
        pass
