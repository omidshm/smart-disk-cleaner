"""Central multi-HDD SQLite catalog keyed by Windows Volume Serial Number."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator


@dataclass(frozen=True)
class VolumeInfo:
    """Identifies a physical/logical disk independent of changing drive letters."""

    volume_id: str
    label: str
    drive_letter: str
    fs_type: str
    total_bytes: int
    free_bytes: int
    root_path: str
    physical_disk: int | None = None
    media_type: str = ""
    disk_model: str = ""


_HW_CACHE_LOCK = threading.Lock()
_HW_CACHE: dict[str, Any] = {"ts": 0.0, "data": {}}


def get_physical_disk_hardware_map(force_refresh: bool = False) -> dict[int, dict[str, str]]:
    """Query Windows Get-PhysicalDisk once (cached 60s) for model, bus type, and SSD/HDD media type."""
    if os.name != "nt":
        return {}
    now = time.monotonic()
    with _HW_CACHE_LOCK:
        if not force_refresh and _HW_CACHE["ts"] > 0 and (now - _HW_CACHE["ts"]) < 300.0:
            return dict(_HW_CACHE["data"])

    mapping: dict[int, dict[str, str]] = {}
    try:
        proc = subprocess.run(
            [
                "powershell", "-NoProfile", "-Command",
                "Get-PhysicalDisk | Select-Object DeviceId,FriendlyName,MediaType,BusType | ConvertTo-Json -Compress",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            raw = json.loads(proc.stdout)
            rows = raw if isinstance(raw, list) else [raw]
            for r in rows:
                try:
                    did = int(r.get("DeviceId"))
                except (TypeError, ValueError):
                    continue
                mapping[did] = {
                    "model": str(r.get("FriendlyName") or "").strip(),
                    "media_type": str(r.get("MediaType") or "").strip(),
                    "bus_type": str(r.get("BusType") or "").strip(),
                }
    except Exception:
        pass

    with _HW_CACHE_LOCK:
        if mapping:
            _HW_CACHE["data"] = mapping
        _HW_CACHE["ts"] = time.monotonic()
        return dict(_HW_CACHE["data"])


def get_seek_penalty(target_path: str | Path) -> bool | None:
    """Return True if device incurs seek penalty (HDD), False if no seek penalty (SSD), None if unsupported."""
    if os.name != "nt":
        return None
    drive_str = Path(target_path).resolve().drive
    if not drive_str:
        return None
    device_path = f"\\\\.\\{drive_str}"

    class STORAGE_PROPERTY_QUERY(ctypes.Structure):
        _fields_ = [("PropertyId", wt.DWORD), ("QueryType", wt.DWORD), ("AdditionalParameters", ctypes.c_byte * 1)]

    class DEVICE_SEEK_PENALTY_DESCRIPTOR(ctypes.Structure):
        _fields_ = [("Version", wt.DWORD), ("Size", wt.DWORD), ("IncursSeekPenalty", ctypes.c_ubyte)]

    handle = ctypes.windll.kernel32.CreateFileW(device_path, 0, 3, None, 3, 0, None)
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    if handle == INVALID_HANDLE_VALUE or handle == 0:
        return None
    try:
        q = STORAGE_PROPERTY_QUERY(7, 0)
        d = DEVICE_SEEK_PENALTY_DESCRIPTOR()
        br = wt.DWORD()
        ok = ctypes.windll.kernel32.DeviceIoControl(
            handle, 0x002D1400, ctypes.byref(q), ctypes.sizeof(q),
            ctypes.byref(d), ctypes.sizeof(d), ctypes.byref(br), None,
        )
        return bool(d.IncursSeekPenalty) if ok else None
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def resolve_disk_hardware(target_path: str | Path, physical_disk: int | None) -> dict[str, str]:
    """Classify SSD vs HDD and return physical disk model & bus type."""
    hw_map = get_physical_disk_hardware_map()
    info = hw_map.get(physical_disk, {}) if physical_disk is not None else {}
    model = info.get("model", "")
    bus_type = info.get("bus_type", "")
    raw_media = info.get("media_type", "")

    if raw_media in ("SSD", "HDD"):
        media_type = raw_media
    elif bus_type.upper() == "NVME" or any(tok in model.lower() for tok in ("ssd", "nvme", "solid state")):
        media_type = "SSD"
    else:
        sp = get_seek_penalty(target_path)
        if sp is False:
            media_type = "SSD"
        elif sp is True:
            media_type = "HDD"
        else:
            media_type = "HDD" if physical_disk is not None else "Disk"

    return {"media_type": media_type, "model": model, "bus_type": bus_type}


def get_physical_disk_number(target_path: str | Path) -> int | None:
    """Resolve Windows physical disk number (e.g. PhysicalDrive3 -> 3) without admin privileges."""
    if os.name != "nt":
        return None
    drive_str = Path(target_path).resolve().drive
    if not drive_str:
        return None
    device_path = f"\\\\.\\{drive_str}"
    OPEN_EXISTING = 3
    FILE_SHARE_READ_WRITE = 3
    IOCTL_STORAGE_GET_DEVICE_NUMBER = 0x002D1080

    class STORAGE_DEVICE_NUMBER(ctypes.Structure):
        _fields_ = [
            ("DeviceType", wt.DWORD),
            ("DeviceNumber", wt.DWORD),
            ("PartitionNumber", wt.DWORD),
        ]

    handle = ctypes.windll.kernel32.CreateFileW(
        device_path, 0, FILE_SHARE_READ_WRITE, None, OPEN_EXISTING, 0, None
    )
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    if handle == INVALID_HANDLE_VALUE or handle == 0:
        return None
    try:
        sdn = STORAGE_DEVICE_NUMBER()
        bytes_ret = wt.DWORD()
        ok = ctypes.windll.kernel32.DeviceIoControl(
            handle,
            IOCTL_STORAGE_GET_DEVICE_NUMBER,
            None,
            0,
            ctypes.byref(sdn),
            ctypes.sizeof(sdn),
            ctypes.byref(bytes_ret),
            None,
        )
        return int(sdn.DeviceNumber) if ok else None
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def get_volume_info(target_path: str | Path) -> VolumeInfo:
    """Resolve stable Windows volume serial number, label, and capacity for a path."""
    resolved = Path(target_path).resolve()
    drive_str = resolved.drive  # e.g. "E:" or ""
    if drive_str:
        root = Path(drive_str + "\\")
        root_str = str(root)
    else:
        root = Path(resolved.anchor or resolved)
        root_str = str(root)

    label = ""
    fs_type = ""
    serial_hex = ""

    if os.name == "nt" and drive_str:
        vol_name_buf = ctypes.create_unicode_buffer(261)
        fs_name_buf = ctypes.create_unicode_buffer(261)
        serial_num = ctypes.c_uint32()
        max_comp_len = ctypes.c_uint32()
        flags = ctypes.c_uint32()
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(root_str),
            vol_name_buf,
            len(vol_name_buf),
            ctypes.byref(serial_num),
            ctypes.byref(max_comp_len),
            ctypes.byref(flags),
            fs_name_buf,
            len(fs_name_buf),
        )
        if ok:
            label = vol_name_buf.value or f"Drive_{drive_str[0]}"
            fs_type = fs_name_buf.value or "NTFS"
            val = serial_num.value
            serial_hex = f"{(val >> 16) & 0xFFFF:04X}-{val & 0xFFFF:04X}"

    if not serial_hex:
        # Fallback for sandbox/virtual/UNC paths
        digest = hashlib.blake2b(root_str.lower().encode("utf-8"), digest_size=6).hexdigest().upper()
        serial_hex = f"VIRT-{digest}"
        label = label or (drive_str or resolved.name or "LocalRoot")
        fs_type = fs_type or "UNKNOWN"

    try:
        usage = shutil.disk_usage(resolved if resolved.exists() else root)
        total_bytes, free_bytes = usage.total, usage.free
    except OSError:
        total_bytes, free_bytes = 0, 0

    phys_disk = get_physical_disk_number(root)
    hw = resolve_disk_hardware(root, phys_disk)

    return VolumeInfo(
        volume_id=serial_hex,
        label=label,
        drive_letter=drive_str,
        fs_type=fs_type,
        total_bytes=total_bytes,
        free_bytes=free_bytes,
        root_path=root_str,
        physical_disk=phys_disk,
        media_type=hw["media_type"],
        disk_model=hw["model"],
    )


class CatalogDB:
    """Thread-safe WAL-mode SQLite catalog tracking files across online and offline HDDs."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=60.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS volumes (
                    volume_id TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    drive_letter TEXT NOT NULL DEFAULT '',
                    fs_type TEXT NOT NULL DEFAULT '',
                    total_bytes INTEGER NOT NULL DEFAULT 0,
                    free_bytes INTEGER NOT NULL DEFAULT 0,
                    root_path TEXT NOT NULL DEFAULT '',
                    physical_disk INTEGER,
                    media_type TEXT NOT NULL DEFAULT '',
                    disk_model TEXT NOT NULL DEFAULT '',
                    last_scan_at REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS scans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    volume_id TEXT NOT NULL,
                    scan_root TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    finished_at REAL,
                    file_count INTEGER NOT NULL DEFAULT 0,
                    total_bytes INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'running'
                );

                CREATE TABLE IF NOT EXISTS files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    volume_id TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    parent_rel TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    ext TEXT NOT NULL,
                    category TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    ctime_ns INTEGER NOT NULL,
                    atime_ns INTEGER NOT NULL,
                    partial_hash TEXT,
                    full_hash TEXT,
                    has_extracted_sibling INTEGER NOT NULL DEFAULT 0,
                    trash_score INTEGER NOT NULL DEFAULT 0,
                    trash_reasons TEXT NOT NULL DEFAULT '[]',
                    media_meta TEXT NOT NULL DEFAULT '{}',
                    bloat_score REAL NOT NULL DEFAULT 0,
                    est_saved_bytes INTEGER NOT NULL DEFAULT 0,
                    media_status TEXT NOT NULL DEFAULT 'pending',
                    last_scan_id INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(volume_id, rel_path)
                );

                CREATE INDEX IF NOT EXISTS idx_files_size ON files(size);
                CREATE INDEX IF NOT EXISTS idx_files_partial ON files(size, partial_hash);
                CREATE INDEX IF NOT EXISTS idx_files_full_hash ON files(full_hash);
                CREATE INDEX IF NOT EXISTS idx_files_vol_cat ON files(volume_id, category);
                CREATE INDEX IF NOT EXISTS idx_files_trash ON files(trash_score DESC, size DESC);
                CREATE INDEX IF NOT EXISTS idx_files_bloat ON files(category, bloat_score DESC, est_saved_bytes DESC);

                CREATE TABLE IF NOT EXISTS actions_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    action_type TEXT NOT NULL,
                    volume_id TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    dest_path TEXT NOT NULL DEFAULT '',
                    bytes_before INTEGER NOT NULL DEFAULT 0,
                    bytes_after INTEGER NOT NULL DEFAULT 0,
                    bytes_saved INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'done',
                    details TEXT NOT NULL DEFAULT '{}',
                    restored_at REAL,
                    purged_at REAL
                );
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(volumes)").fetchall()}
            if "physical_disk" not in cols:
                conn.execute("ALTER TABLE volumes ADD COLUMN physical_disk INTEGER")
            if "media_type" not in cols:
                conn.execute("ALTER TABLE volumes ADD COLUMN media_type TEXT NOT NULL DEFAULT ''")
            if "disk_model" not in cols:
                conn.execute("ALTER TABLE volumes ADD COLUMN disk_model TEXT NOT NULL DEFAULT ''")

            action_cols = {r["name"] for r in conn.execute("PRAGMA table_info(actions_log)").fetchall()}
            if "restored_at" not in action_cols:
                conn.execute("ALTER TABLE actions_log ADD COLUMN restored_at REAL")
            if "purged_at" not in action_cols:
                conn.execute("ALTER TABLE actions_log ADD COLUMN purged_at REAL")

            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_actions_created ON actions_log(created_at DESC, id DESC);
                CREATE INDEX IF NOT EXISTS idx_actions_type_vol ON actions_log(action_type, volume_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_actions_dest ON actions_log(dest_path);
                """
            )

    def upsert_volume(self, vol: VolumeInfo) -> None:
        now = time.time()
        with self._write_lock, self.connect() as conn:
            conn.execute(
                """
                INSERT INTO volumes (volume_id, label, drive_letter, fs_type, total_bytes, free_bytes, root_path, physical_disk, media_type, disk_model, last_scan_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(volume_id) DO UPDATE SET
                    label = excluded.label,
                    drive_letter = excluded.drive_letter,
                    fs_type = excluded.fs_type,
                    total_bytes = excluded.total_bytes,
                    free_bytes = excluded.free_bytes,
                    root_path = excluded.root_path,
                    physical_disk = excluded.physical_disk,
                    media_type = excluded.media_type,
                    disk_model = excluded.disk_model,
                    last_scan_at = excluded.last_scan_at
                """,
                (vol.volume_id, vol.label, vol.drive_letter, vol.fs_type, vol.total_bytes, vol.free_bytes, vol.root_path, vol.physical_disk, vol.media_type, vol.disk_model, now),
            )

    def list_volumes(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT v.*,
                       COUNT(f.id) AS indexed_files,
                       COALESCE(SUM(f.size), 0) AS indexed_bytes
                FROM volumes v
                LEFT JOIN files f ON f.volume_id = v.volume_id
                GROUP BY v.volume_id
                ORDER BY v.last_scan_at DESC
                """
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["is_online"] = self._is_volume_online(item["volume_id"], item["root_path"])
            result.append(item)
        return result

    @staticmethod
    def _is_volume_online(volume_id: str, root_path: str) -> bool:
        if not root_path:
            return False
        p = Path(root_path)
        if not p.exists():
            return False
        if volume_id.startswith("VIRT-"):
            return True
        try:
            current = get_volume_info(p)
            return current.volume_id == volume_id
        except Exception:
            return False

    def resolve_live_path(self, volume_id: str, rel_path: str) -> Path | None:
        """Resolve an indexed file to a currently mounted Windows path if its volume is online."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT root_path FROM volumes WHERE volume_id = ?", (volume_id,)
            ).fetchone()
        if not row:
            return None
        root_path = row["root_path"]
        if not self._is_volume_online(volume_id, root_path):
            return None
        candidate = Path(root_path) / rel_path
        return candidate if candidate.exists() else None

    def start_scan(self, volume_id: str, scan_root: str) -> int:
        with self._write_lock, self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO scans (volume_id, scan_root, started_at, status) VALUES (?, ?, ?, 'running')",
                (volume_id, scan_root, time.time()),
            )
            return int(cur.lastrowid)

    def finish_scan(self, scan_id: int, file_count: int, total_bytes: int, status: str = "completed") -> None:
        with self._write_lock, self.connect() as conn:
            conn.execute(
                "UPDATE scans SET finished_at = ?, file_count = ?, total_bytes = ?, status = ? WHERE id = ?",
                (time.time(), file_count, total_bytes, status, scan_id),
            )

    def executemany_write(self, sql: str, rows: Iterable[tuple[Any, ...]]) -> None:
        row_list = list(rows)
        if not row_list:
            return
        with self._write_lock, self.connect() as conn:
            conn.executemany(sql, row_list)

    def upsert_file_batch(self, rows: Iterable[tuple[Any, ...]]) -> None:
        row_list = list(rows)
        if not row_list:
            return
        with self._write_lock, self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO files (
                    volume_id, rel_path, parent_rel, filename, ext, category,
                    size, mtime_ns, ctime_ns, atime_ns, has_extracted_sibling, last_scan_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(volume_id, rel_path) DO UPDATE SET
                    parent_rel = excluded.parent_rel,
                    filename = excluded.filename,
                    ext = excluded.ext,
                    category = excluded.category,
                    has_extracted_sibling = excluded.has_extracted_sibling,
                    last_scan_id = excluded.last_scan_id,
                    partial_hash = CASE
                        WHEN files.size != excluded.size OR files.mtime_ns != excluded.mtime_ns THEN NULL
                        ELSE files.partial_hash
                    END,
                    full_hash = CASE
                        WHEN files.size != excluded.size OR files.mtime_ns != excluded.mtime_ns THEN NULL
                        ELSE files.full_hash
                    END,
                    media_meta = CASE
                        WHEN files.size != excluded.size OR files.mtime_ns != excluded.mtime_ns THEN '{}'
                        ELSE files.media_meta
                    END,
                    bloat_score = CASE
                        WHEN files.size != excluded.size OR files.mtime_ns != excluded.mtime_ns THEN 0
                        ELSE files.bloat_score
                    END,
                    est_saved_bytes = CASE
                        WHEN files.size != excluded.size OR files.mtime_ns != excluded.mtime_ns THEN 0
                        ELSE files.est_saved_bytes
                    END,
                    media_status = CASE
                        WHEN files.size != excluded.size OR files.mtime_ns != excluded.mtime_ns THEN 'pending'
                        ELSE files.media_status
                    END,
                    size = excluded.size,
                    mtime_ns = excluded.mtime_ns,
                    ctime_ns = excluded.ctime_ns,
                    atime_ns = excluded.atime_ns
                """,
                row_list,
            )

    def prune_missing_in_scan(self, volume_id: str, scan_prefix_rel: str, scan_id: int) -> int:
        """Remove rows under the scanned subtree that were not seen in this completed scan."""
        with self._write_lock, self.connect() as conn:
            if not scan_prefix_rel:
                cur = conn.execute(
                    "DELETE FROM files WHERE volume_id = ? AND last_scan_id != ?",
                    (volume_id, scan_id),
                )
            else:
                prefix_like = scan_prefix_rel.rstrip("\\/") + "\\%"
                cur = conn.execute(
                    """
                    DELETE FROM files
                    WHERE volume_id = ?
                      AND (rel_path = ? OR rel_path LIKE ?)
                      AND last_scan_id != ?
                    """,
                    (volume_id, scan_prefix_rel, prefix_like, scan_id),
                )
            return int(cur.rowcount)

    def delete_file_record(self, file_id: int) -> None:
        with self._write_lock, self.connect() as conn:
            conn.execute("DELETE FROM files WHERE id = ?", (file_id,))

    def checkpoint(self) -> None:
        """Flush WAL journal safely before system shutdown."""
        with self._write_lock, self.connect() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")

    def log_action(
        self,
        action_type: str,
        volume_id: str,
        source_path: str,
        dest_path: str = "",
        bytes_before: int = 0,
        bytes_after: int = 0,
        status: str = "done",
        details: dict[str, Any] | None = None,
        bytes_saved: int | None = None,
    ) -> int:
        saved = max(0, bytes_before - bytes_after) if bytes_saved is None else int(bytes_saved)
        with self._write_lock, self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO actions_log (
                    created_at, action_type, volume_id, source_path, dest_path,
                    bytes_before, bytes_after, bytes_saved, status, details
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(),
                    action_type,
                    volume_id,
                    source_path,
                    dest_path,
                    bytes_before,
                    bytes_after,
                    saved,
                    status,
                    json.dumps(details or {}),
                ),
            )
            return int(cur.lastrowid)

    def get_action(self, action_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM actions_log WHERE id = ?", (action_id,)).fetchone()
        return dict(row) if row else None

    def mark_action_restored(self, action_id: int, restored_at: float | None = None) -> None:
        ts = time.time() if restored_at is None else restored_at
        with self._write_lock, self.connect() as conn:
            conn.execute(
                "UPDATE actions_log SET status = 'restored', restored_at = ? WHERE id = ?",
                (ts, action_id),
            )

    def mark_quarantine_purged(self, dest_path: str, purged_at: float | None = None) -> int:
        """Mark any active action whose quarantined backup matches dest_path as purged."""
        ts = time.time() if purged_at is None else purged_at
        with self._write_lock, self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE actions_log
                SET status = 'purged', purged_at = ?
                WHERE dest_path = ? AND status = 'done'
                """,
                (ts, dest_path),
            )
            return int(cur.rowcount)

    def query_actions(
        self,
        volume_id: str | None = None,
        action_filter: str = "",
        status_filter: str = "",
        search: str = "",
        limit: int = 40,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Return paginated action history plus aggregate counts."""
        clauses: list[str] = []
        params: list[Any] = []

        if volume_id:
            clauses.append("a.volume_id = ?")
            params.append(volume_id)

        af = action_filter.strip()
        if af == "cleanup_quarantine":
            clauses.append("a.action_type IN ('cleanup_quarantine', 'quarantine')")
        elif af == "cleanup_delete":
            clauses.append("a.action_type LIKE '%_strict_delete' OR a.action_type = 'cleanup_delete'")
        elif af == "encode_video":
            clauses.append("a.action_type IN ('encode_video', 'encode_video_strict_delete')")
        elif af == "encode_image":
            clauses.append("a.action_type IN ('encode_image', 'encode_image_strict_delete')")
        elif af == "hardlink":
            clauses.append("a.action_type = 'hardlink'")
        elif af == "restore":
            clauses.append("a.action_type LIKE 'restore%'")
        elif af == "purge":
            clauses.append("a.action_type IN ('quarantine_purge', 'quarantine_flush')")
        elif af:
            clauses.append("a.action_type = ?")
            params.append(af)

        sf = status_filter.strip()
        if sf == "restorable":
            clauses.append(
                "a.status = 'done' AND a.action_type IN ('cleanup_quarantine', 'quarantine', 'encode_video', 'encode_image', 'hardlink')"
            )
        elif sf in ("done", "restored", "purged"):
            clauses.append("a.status = ?")
            params.append(sf)

        q = search.strip()
        if q:
            like = f"%{q}%"
            clauses.append("(a.source_path LIKE ? OR a.dest_path LIKE ? OR a.details LIKE ?)")
            params.extend([like, like, like])

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.connect() as conn:
            total_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM actions_log a {where}",
                params,
            ).fetchone()
            summary_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_actions,
                    SUM(CASE WHEN status = 'done' AND action_type IN ('cleanup_quarantine', 'quarantine', 'encode_video', 'encode_image', 'hardlink') THEN 1 ELSE 0 END) AS restorable_count,
                    SUM(CASE WHEN status = 'restored' THEN 1 ELSE 0 END) AS restored_count,
                    SUM(CASE WHEN status = 'purged' THEN 1 ELSE 0 END) AS purged_count,
                    COALESCE(SUM(CASE WHEN status != 'restored' THEN bytes_saved ELSE 0 END), 0) AS net_saved_bytes
                FROM actions_log
                """
            ).fetchone()
            rows = conn.execute(
                f"""
                SELECT a.*, v.label AS volume_label, v.drive_letter, v.root_path AS volume_root
                FROM actions_log a
                LEFT JOIN volumes v ON v.volume_id = a.volume_id
                {where}
                ORDER BY a.created_at DESC, a.id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()

        return {
            "items": [dict(r) for r in rows],
            "total_items": int(total_row["cnt"]) if total_row else 0,
            "summary": {
                "total_actions": int(summary_row["total_actions"] or 0) if summary_row else 0,
                "restorable_count": int(summary_row["restorable_count"] or 0) if summary_row else 0,
                "restored_count": int(summary_row["restored_count"] or 0) if summary_row else 0,
                "purged_count": int(summary_row["purged_count"] or 0) if summary_row else 0,
                "net_saved_bytes": int(summary_row["net_saved_bytes"] or 0) if summary_row else 0,
            },
        }

    def upsert_restored_file(
        self,
        *,
        volume_id: str,
        rel_path: str,
        category: str,
        size: int,
        mtime_ns: int,
        ctime_ns: int,
        atime_ns: int,
        partial_hash: str | None = None,
        full_hash: str | None = None,
        media_meta: str = "{}",
        media_status: str = "pending",
        file_id: int | None = None,
    ) -> None:
        """Restore or re-index a file row in the catalog after an undo/restore operation."""
        p = Path(rel_path)
        parent_rel = "" if str(p.parent) in ("", ".") else str(p.parent)
        filename = p.name
        ext = p.suffix.lower()
        with self._write_lock, self.connect() as conn:
            latest_scan = conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS sid FROM scans WHERE volume_id = ?",
                (volume_id,),
            ).fetchone()
            scan_id = int(latest_scan["sid"]) if latest_scan else 0
            if file_id is not None:
                existing = conn.execute("SELECT id FROM files WHERE id = ?", (file_id,)).fetchone()
                if existing:
                    conn.execute(
                        """
                        UPDATE files
                        SET volume_id = ?,
                            rel_path = ?,
                            parent_rel = ?,
                            filename = ?,
                            ext = ?,
                            category = ?,
                            size = ?,
                            mtime_ns = ?,
                            ctime_ns = ?,
                            atime_ns = ?,
                            partial_hash = ?,
                            full_hash = ?,
                            media_meta = ?,
                            bloat_score = 0,
                            est_saved_bytes = 0,
                            media_status = ?
                        WHERE id = ?
                        """,
                        (
                            volume_id,
                            rel_path,
                            parent_rel,
                            filename,
                            ext,
                            category,
                            size,
                            mtime_ns,
                            ctime_ns,
                            atime_ns,
                            partial_hash,
                            full_hash,
                            media_meta,
                            media_status,
                            file_id,
                        ),
                    )
                    return
            conn.execute(
                """
                INSERT INTO files (
                    volume_id, rel_path, parent_rel, filename, ext, category,
                    size, mtime_ns, ctime_ns, atime_ns, partial_hash, full_hash,
                    media_meta, media_status, last_scan_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(volume_id, rel_path) DO UPDATE SET
                    parent_rel = excluded.parent_rel,
                    filename = excluded.filename,
                    ext = excluded.ext,
                    category = excluded.category,
                    size = excluded.size,
                    mtime_ns = excluded.mtime_ns,
                    ctime_ns = excluded.ctime_ns,
                    atime_ns = excluded.atime_ns,
                    partial_hash = excluded.partial_hash,
                    full_hash = excluded.full_hash,
                    media_meta = excluded.media_meta,
                    bloat_score = 0,
                    est_saved_bytes = 0,
                    media_status = excluded.media_status
                """,
                (
                    volume_id,
                    rel_path,
                    parent_rel,
                    filename,
                    ext,
                    category,
                    size,
                    mtime_ns,
                    ctime_ns,
                    atime_ns,
                    partial_hash,
                    full_hash,
                    media_meta,
                    media_status,
                    scan_id,
                ),
            )
