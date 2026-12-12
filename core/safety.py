"""Shared safe file operations: quarantine, rolling buffer, strict swap, hardlink, staging, and history restore."""

from __future__ import annotations

import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from config import QUARANTINE_DIR_NAME, CleanerSettings
from core.catalog import CatalogDB, get_volume_info
from core.scanner import classify_extension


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


def purge_oldest_quarantine(
    quarantine_root: Path,
    bytes_needed_free: int,
    *,
    db: CatalogDB | None = None,
    volume_id: str = "",
    action_type: str = "quarantine_purge",
) -> int:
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
            if db is not None:
                db.mark_quarantine_purged(str(fp))
                try:
                    rel_q = str(fp.relative_to(quarantine_root))
                except ValueError:
                    rel_q = fp.name
                db.log_action(
                    action_type=action_type,
                    volume_id=volume_id,
                    source_path=str(fp),
                    dest_path="",
                    bytes_before=size,
                    bytes_after=0,
                    bytes_saved=0,
                    details={"reason": action_type, "rel_path": rel_q},
                )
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
    bytes_after: int = 0,
    bytes_saved: int | None = None,
) -> tuple[str, str]:
    """Safely remove or quarantine a file according to safety_mode and rolling buffer limit.

    Returns (final_status, destination_path_str).
    """
    src_stat = src_path.stat() if src_path.exists() else None
    src_size = src_stat.st_size if src_stat else 0
    details: dict[str, Any] = dict(extra_details or {})
    details.setdefault("rel_path", rel_path)
    details.setdefault("safety_mode", settings.safety_mode)
    if src_stat is not None:
        details.setdefault("orig_mtime_ns", src_stat.st_mtime_ns)
        details.setdefault("orig_ctime_ns", src_stat.st_ctime_ns)
        details.setdefault("orig_atime_ns", src_stat.st_atime_ns)

    if settings.safety_mode == "strict":
        src_path.unlink()
        db.log_action(
            action_type=f"{action_type}_strict_delete",
            volume_id=volume_id,
            source_path=str(src_path),
            dest_path="",
            bytes_before=src_size,
            bytes_after=bytes_after,
            bytes_saved=bytes_saved,
            details=details,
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
            purge_oldest_quarantine(
                q_root,
                need_to_free,
                db=db,
                volume_id=volume_id,
                action_type="quarantine_purge",
            )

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
        bytes_after=bytes_after,
        bytes_saved=bytes_saved,
        details=details,
    )
    return ("quarantined", str(dest))


def replace_with_hardlink(
    dup_path: Path,
    keeper_path: Path,
    volume_id: str,
    db: CatalogDB,
    extra_details: dict | None = None,
) -> bool:
    """Replace duplicate on same NTFS volume with a hardlink pointing to keeper_path."""
    if not dup_path.exists() or not keeper_path.exists():
        return False
    if dup_path.resolve() == keeper_path.resolve():
        return False
    dup_stat = dup_path.stat()
    dup_size = dup_stat.st_size
    details: dict[str, Any] = dict(extra_details or {})
    details.setdefault("orig_mtime_ns", dup_stat.st_mtime_ns)
    details.setdefault("orig_ctime_ns", dup_stat.st_ctime_ns)
    details.setdefault("orig_atime_ns", dup_stat.st_atime_ns)
    details.setdefault("keeper_path", str(keeper_path))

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
            details=details,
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


def _parse_details(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _resolve_action_paths(
    action_row: dict[str, Any],
    vol_info: dict[str, Any] | None,
) -> tuple[Path, Path | None, Path | None, dict[str, Any]]:
    """Resolve current source, backup/keeper, and encoded-output paths even if drive letters changed."""
    details = _parse_details(action_row.get("details"))
    src_raw = str(action_row.get("source_path") or "")
    dst_raw = str(action_row.get("dest_path") or "")
    rel_path = str(details.get("rel_path") or "")
    vol_root = str(vol_info.get("root_path") or "") if vol_info else ""

    source_path = Path(vol_root) / rel_path if (vol_root and rel_path) else Path(src_raw)

    dest_path: Path | None = Path(dst_raw) if dst_raw else None
    if dest_path is not None and not dest_path.exists() and vol_root and rel_path:
        alt_q = Path(vol_root) / QUARANTINE_DIR_NAME / rel_path
        if alt_q.exists():
            dest_path = alt_q

    final_path: Path | None = None
    new_rel = str(details.get("new_rel_path") or "")
    if vol_root and new_rel:
        final_path = Path(vol_root) / new_rel
    elif details.get("final_path"):
        final_path = Path(str(details["final_path"]))

    return source_path, dest_path, final_path, details


def classify_action_state(
    action_row: dict[str, Any],
    vol_map: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Compute live restorability and human-readable state for an actions_log row."""
    atype = str(action_row.get("action_type") or "")
    status = str(action_row.get("status") or "done")
    vol_id = str(action_row.get("volume_id") or "")
    vol_info = vol_map.get(vol_id)
    details = _parse_details(action_row.get("details"))

    if atype.startswith("restore"):
        return {"can_restore": False, "state_label": "restore_record", "parsed_details": details}
    if atype in ("quarantine_purge", "quarantine_flush"):
        return {"can_restore": False, "state_label": "purge_record", "parsed_details": details}
    if status == "restored":
        return {"can_restore": False, "state_label": "restored", "parsed_details": details}
    if status == "purged":
        return {"can_restore": False, "state_label": "purged", "parsed_details": details}
    if atype.endswith("_strict_delete") or atype == "cleanup_delete":
        return {"can_restore": False, "state_label": "strict_deleted", "parsed_details": details}

    if vol_info is not None and not vol_info.get("is_online"):
        return {"can_restore": False, "state_label": "volume_offline", "parsed_details": details}

    src_p, dst_p, _, _ = _resolve_action_paths(action_row, vol_info)

    if atype in ("cleanup_quarantine", "quarantine"):
        if dst_p is not None and dst_p.exists():
            return {"can_restore": True, "state_label": "in_quarantine", "parsed_details": details}
        return {"can_restore": False, "state_label": "backup_missing", "parsed_details": details}

    if atype in ("encode_video", "encode_image"):
        if dst_p is not None and dst_p.exists():
            return {"can_restore": True, "state_label": "encoded_revertible", "parsed_details": details}
        return {"can_restore": False, "state_label": "backup_missing", "parsed_details": details}

    if atype == "hardlink":
        if dst_p is not None and src_p.exists() and dst_p.exists():
            try:
                if os.stat(src_p).st_ino == os.stat(dst_p).st_ino:
                    return {"can_restore": True, "state_label": "hardlink_active", "parsed_details": details}
                return {"can_restore": False, "state_label": "already_unlinked", "parsed_details": details}
            except OSError:
                return {"can_restore": False, "state_label": "backup_missing", "parsed_details": details}
        return {"can_restore": False, "state_label": "backup_missing", "parsed_details": details}

    return {"can_restore": False, "state_label": status, "parsed_details": details}


def _unique_conflict_path(target: Path) -> Path:
    idx = 1
    while True:
        cand = target.with_name(f"{target.stem} (restored {idx}){target.suffix}")
        if not cand.exists():
            return cand
        idx += 1


def _reindex_restored_target(
    db: CatalogDB,
    volume_id: str,
    target_path: Path,
    vol_info: dict[str, Any] | None,
    details: dict[str, Any],
    *,
    file_id: int | None = None,
    media_status: str = "pending",
) -> None:
    if not target_path.exists():
        return
    try:
        st = target_path.stat()
    except OSError:
        return
    vol_root = str(vol_info.get("root_path") or "") if vol_info else ""
    rel_path = str(details.get("rel_path") or "")
    if vol_root:
        try:
            rel_path = str(target_path.relative_to(Path(vol_root)))
        except ValueError:
            pass
    if not rel_path:
        rel_path = target_path.name
    category = str(details.get("category") or classify_extension(target_path.name, target_path.suffix))
    db.upsert_restored_file(
        volume_id=volume_id,
        rel_path=rel_path,
        category=category,
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        ctime_ns=st.st_ctime_ns,
        atime_ns=st.st_atime_ns,
        partial_hash=details.get("partial_hash"),
        full_hash=details.get("full_hash"),
        media_meta=str(details.get("orig_media_meta") or "{}"),
        media_status=media_status,
        file_id=file_id,
    )


def _restore_quarantined_file(
    qp: Path,
    target: Path,
    conflict_mode: str,
) -> tuple[bool, Path | None, str]:
    if not qp.exists():
        return False, None, f"Quarantined backup missing: {qp}"
    if target.exists():
        if conflict_mode == "rename":
            target = _unique_conflict_path(target)
        else:
            return False, None, f"Destination already exists: {target}"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(qp), str(target))
    return True, target, ""


def restore_action(
    action_id: int,
    db: CatalogDB,
    settings: CleanerSettings,
    *,
    remove_encoded: bool = True,
    conflict_mode: str = "error",
) -> dict[str, Any]:
    """Undo/restore a previously logged file change (quarantine, encode, or hardlink)."""
    row = db.get_action(action_id)
    if not row:
        return {"ok": False, "action_id": action_id, "error": "History entry not found"}

    vol_map = {v["volume_id"]: v for v in db.list_volumes()}
    state = classify_action_state(row, vol_map)
    if not state["can_restore"]:
        return {
            "ok": False,
            "action_id": action_id,
            "error": f"Cannot restore action in state '{state['state_label']}'",
        }

    atype = str(row["action_type"])
    vol_id = str(row["volume_id"])
    vol_info = vol_map.get(vol_id)
    src_p, dst_p, final_p, details = _resolve_action_paths(row, vol_info)

    if atype in ("cleanup_quarantine", "quarantine"):
        assert dst_p is not None
        ok, restored_target, err = _restore_quarantined_file(dst_p, src_p, conflict_mode)
        if not ok or restored_target is None:
            return {"ok": False, "action_id": action_id, "error": err}
        _reindex_restored_target(db, vol_id, restored_target, vol_info, details)
        db.mark_action_restored(action_id)
        restored_size = restored_target.stat().st_size if restored_target.exists() else int(row["bytes_before"] or 0)
        new_id = db.log_action(
            action_type="restore_quarantine",
            volume_id=vol_id,
            source_path=str(dst_p),
            dest_path=str(restored_target),
            bytes_before=0,
            bytes_after=restored_size,
            bytes_saved=0,
            details={"restored_action_id": action_id, "rel_path": details.get("rel_path", "")},
        )
        return {"ok": True, "action_id": action_id, "restore_action_id": new_id, "restored_path": str(restored_target)}

    if atype in ("encode_video", "encode_image"):
        assert dst_p is not None
        if not dst_p.exists():
            return {"ok": False, "action_id": action_id, "error": f"Quarantined original missing: {dst_p}"}

        target = src_p
        removed_enc = ""
        if final_p is not None and final_p.exists() and remove_encoded:
            if final_p.resolve() != target.resolve() and target.exists():
                if conflict_mode == "rename":
                    target = _unique_conflict_path(target)
                else:
                    return {"ok": False, "action_id": action_id, "error": f"Destination already exists: {target}"}

            tmp_enc = final_p.with_name(f".__undo_enc_{uuid.uuid4().hex[:8]}_{final_p.name}")
            os.replace(final_p, tmp_enc)
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(dst_p), str(target))
                tmp_enc.unlink(missing_ok=True)
                removed_enc = str(final_p)
            except Exception as exc:
                if not final_p.exists() and tmp_enc.exists():
                    os.replace(tmp_enc, final_p)
                return {"ok": False, "action_id": action_id, "error": f"Restore failed: {exc}"}
        else:
            ok, restored_target, err = _restore_quarantined_file(dst_p, target, conflict_mode)
            if not ok or restored_target is None:
                return {"ok": False, "action_id": action_id, "error": err}
            target = restored_target

        fid_val = details.get("file_id")
        file_id_int = int(fid_val) if isinstance(fid_val, (int, str)) and str(fid_val).isdigit() else None
        _reindex_restored_target(
            db,
            vol_id,
            target,
            vol_info,
            details,
            file_id=file_id_int,
            media_status="pending",
        )
        db.mark_action_restored(action_id)
        restored_size = target.stat().st_size if target.exists() else int(row["bytes_before"] or 0)
        new_id = db.log_action(
            action_type="restore_encode",
            volume_id=vol_id,
            source_path=str(dst_p),
            dest_path=str(target),
            bytes_before=0,
            bytes_after=restored_size,
            bytes_saved=0,
            details={
                "restored_action_id": action_id,
                "removed_encoded_path": removed_enc,
                "rel_path": details.get("rel_path", ""),
            },
        )
        return {
            "ok": True,
            "action_id": action_id,
            "restore_action_id": new_id,
            "restored_path": str(target),
            "removed_encoded_path": removed_enc,
        }

    if atype == "hardlink":
        assert dst_p is not None
        if not src_p.exists() or not dst_p.exists():
            return {"ok": False, "action_id": action_id, "error": "Hardlink source or keeper missing on disk"}
        tmp_copy = src_p.with_name(f".__undo_hl_{uuid.uuid4().hex[:8]}_{src_p.name}")
        try:
            shutil.copy2(dst_p, tmp_copy)
            mtime_ns = details.get("orig_mtime_ns")
            atime_ns = details.get("orig_atime_ns")
            if isinstance(mtime_ns, int) and isinstance(atime_ns, int):
                try:
                    os.utime(tmp_copy, ns=(atime_ns, mtime_ns))
                except OSError:
                    pass
            os.replace(tmp_copy, src_p)
        except Exception as exc:
            tmp_copy.unlink(missing_ok=True)
            return {"ok": False, "action_id": action_id, "error": f"Hardlink restore failed: {exc}"}

        _reindex_restored_target(db, vol_id, src_p, vol_info, details)
        db.mark_action_restored(action_id)
        restored_size = src_p.stat().st_size if src_p.exists() else int(row["bytes_before"] or 0)
        new_id = db.log_action(
            action_type="restore_hardlink",
            volume_id=vol_id,
            source_path=str(dst_p),
            dest_path=str(src_p),
            bytes_before=0,
            bytes_after=restored_size,
            bytes_saved=0,
            details={"restored_action_id": action_id, "rel_path": details.get("rel_path", "")},
        )
        return {"ok": True, "action_id": action_id, "restore_action_id": new_id, "restored_path": str(src_p)}

    return {"ok": False, "action_id": action_id, "error": f"Unsupported action type: {atype}"}


def restore_quarantine_item(
    q_path: Path,
    restore_target: Path,
    db: CatalogDB,
    settings: CleanerSettings,
    *,
    conflict_mode: str = "error",
) -> dict[str, Any]:
    """Restore a quarantined file by path, synchronizing with actions_log if a matching entry exists."""
    with db.connect() as conn:
        match = conn.execute(
            """
            SELECT id FROM actions_log
            WHERE dest_path = ? AND status = 'done'
            ORDER BY id DESC LIMIT 1
            """,
            (str(q_path),),
        ).fetchone()
    if match:
        return restore_action(int(match["id"]), db, settings, remove_encoded=True, conflict_mode=conflict_mode)

    if str(QUARANTINE_DIR_NAME) not in str(q_path):
        return {"ok": False, "error": "Invalid quarantine path"}
    ok, target, err = _restore_quarantined_file(q_path, restore_target, conflict_mode)
    if not ok or target is None:
        return {"ok": False, "error": err}

    vol_id = ""
    vol_info = None
    for v in db.list_volumes():
        if v["is_online"] and v["root_path"]:
            try:
                target.relative_to(Path(v["root_path"]))
                vol_id = v["volume_id"]
                vol_info = v
                break
            except ValueError:
                pass
    _reindex_restored_target(db, vol_id, target, vol_info, {})
    new_id = db.log_action(
        action_type="restore_quarantine",
        volume_id=vol_id,
        source_path=str(q_path),
        dest_path=str(target),
        bytes_before=0,
        bytes_after=target.stat().st_size if target.exists() else 0,
        bytes_saved=0,
        details={"untracked_quarantine": True},
    )
    return {"ok": True, "restore_action_id": new_id, "restored_path": str(target)}
