"""4-stage fast duplicate detector with cross-HDD awareness and smart keeper scoring."""

from __future__ import annotations

import hashlib
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Event
from typing import Any, Callable

from config import CLUTTER_PATH_TOKENS, PROTECTED_PATH_TOKENS, CleanerSettings
from core.catalog import CatalogDB
from core.logger import get_logger
from core.whitelist import (
    SYSTEM_LIB_EXTENSIONS,
    detect_smart_whitelist_folder,
    is_system_or_library_file,
    is_whitelisted_path,
)

COPY_NAME_PATTERN = re.compile(r"(\(\d+\)|copy of| - copy|_copy\b)", re.IGNORECASE)
SLICE_BYTES = 64 * 1024  # 64 KB per sample slice
FULL_CHUNK_BYTES = 4 * 1024 * 1024  # 4 MB sequential buffer


def compute_partial_hash(file_path: Path, size: int) -> str | None:
    """Hash first, middle, and last 64 KB slices using blake2b for minimal HDD seeking."""
    if not file_path.exists():
        return None
    h = hashlib.blake2b(digest_size=16)
    h.update(size.to_bytes(8, "little"))
    try:
        with file_path.open("rb", buffering=SLICE_BYTES) as f:
            if size <= SLICE_BYTES * 3:
                while chunk := f.read(SLICE_BYTES):
                    h.update(chunk)
            else:
                h.update(f.read(SLICE_BYTES))
                f.seek(max(0, (size // 2) - (SLICE_BYTES // 2)))
                h.update(f.read(SLICE_BYTES))
                f.seek(max(0, size - SLICE_BYTES))
                h.update(f.read(SLICE_BYTES))
        return h.hexdigest()
    except OSError:
        return None


def compute_full_hash(file_path: Path) -> str | None:
    """Compute exact full-file blake2b-256 digest using C-level file_digest."""
    if not file_path.exists():
        return None
    try:
        with file_path.open("rb", buffering=FULL_CHUNK_BYTES) as f:
            digest = hashlib.file_digest(
                f,
                lambda: hashlib.blake2b(digest_size=32),
                _bufsize=FULL_CHUNK_BYTES,
            )
        return digest.hexdigest()
    except OSError:
        return None


def score_keeper(row: dict[str, Any], settings: CleanerSettings) -> int:
    """Higher score means better candidate to KEEP as the primary original."""
    score = 0
    rel_low = row["rel_path"].lower()
    name_low = row["filename"].lower()

    # Online files are safer to keep accessible if comparing against offline archive
    if row.get("is_online", True):
        score += 10

    # User priority keep paths
    for p in settings.priority_keep_paths:
        p_norm = p.lower().rstrip("\\/")
        full_candidate = f"{row.get('root_path', '').lower().rstrip('\\/')}\\{rel_low}"
        if p_norm and (p_norm in full_candidate or p_norm in rel_low):
            score += 40

    if any(tok in rel_low for tok in PROTECTED_PATH_TOKENS):
        score += 20
    if any(tok in rel_low for tok in CLUTTER_PATH_TOKENS):
        score -= 25
    if COPY_NAME_PATTERN.search(name_low):
        score -= 20

    depth = rel_low.count("\\") + rel_low.count("/")
    score += max(0, 10 - depth)
    return score


def _hash_candidates(
    rows: list[Any],
    vol_map: dict[str, Any],
    settings: CleanerSettings,
    mode: str,  # "partial" | "full"
    db: CatalogDB,
    progress_cb: Callable[[dict], None] | None,
    cancel_event: Event | None,
) -> tuple[int, int]:
    """Hash rows either sequentially, per physical-disk lane, or multi-threaded."""
    log = get_logger()
    tasks: list[tuple[int, Path, int]] = []
    for r in rows:
        v = vol_map.get(r["volume_id"])
        if not v or not v["is_online"]:
            continue
        tasks.append((int(r["id"]), Path(v["root_path"]) / r["rel_path"], int(r["size"])))

    if not tasks:
        return (0, 0)

    sql = (
        "UPDATE files SET partial_hash = ? WHERE id = ?"
        if mode == "partial"
        else "UPDATE files SET full_hash = ? WHERE id = ?"
    )
    phase_name = "partial_hash" if mode == "partial" else "full_hash"
    batch_flush = 200 if mode == "partial" else 40
    total = len(tasks)
    t0 = time.monotonic()

    def do_one(item: tuple[int, Path, int]) -> tuple[str | None, int, int]:
        fid, fp, sz = item
        if cancel_event and cancel_event.is_set():
            return (None, fid, 0)
        digest = compute_partial_hash(fp, sz) if mode == "partial" else compute_full_hash(fp)
        return (digest, fid, sz if digest else 0)

    computed = 0
    bytes_done = 0
    updates: list[tuple[str, int]] = []

    use_threads = bool(settings.multithread_hashing)
    workers = max(2, min(16, int(settings.hash_threads or 4))) if use_threads else 1

    log.info(
        "[%s] Starting %d file(s) (workers=%d, multithread=%s)",
        phase_name, total, workers, use_threads,
    )

    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(do_one, t) for t in tasks]
            for idx, fut in enumerate(as_completed(futures), start=1):
                if cancel_event and cancel_event.is_set():
                    break
                digest, fid, sz = fut.result()
                if digest:
                    updates.append((digest, fid))
                    computed += 1
                    bytes_done += sz
                if len(updates) >= batch_flush or idx == total:
                    if updates:
                        db.executemany_write(sql, updates)
                        updates.clear()
                    if progress_cb:
                        progress_cb({"phase": phase_name, "done": idx, "total": total})
    else:
        for idx, t in enumerate(tasks, start=1):
            if cancel_event and cancel_event.is_set():
                break
            digest, fid, sz = do_one(t)
            if digest:
                updates.append((digest, fid))
                computed += 1
                bytes_done += sz
            if len(updates) >= batch_flush or idx == total:
                if updates:
                    db.executemany_write(sql, updates)
                    updates.clear()
                if progress_cb:
                    progress_cb({"phase": phase_name, "done": idx, "total": total})

    if updates:
        db.executemany_write(sql, updates)

    elapsed = max(0.01, time.monotonic() - t0)
    mb_s = (bytes_done / (1024 * 1024)) / elapsed
    log.info("[%s] Finished %d/%d files in %.2fs (%.1f MB/s)", phase_name, computed, total, elapsed, mb_s)
    return (computed, bytes_done)


def run_duplicate_hashing(
    db: CatalogDB,
    settings: CleanerSettings,
    volume_id: str | None = None,
    cross_drive: bool = True,
    progress_cb: Callable[[dict], None] | None = None,
    cancel_event: Event | None = None,
) -> dict[str, int]:
    """Run Stage 2 (partial hash) and Stage 3 (full hash) only on colliding size candidates."""
    min_bytes = max(1, int(settings.min_duplicate_bytes))
    vol_map = {v["volume_id"]: v for v in db.list_volumes()}

    # Stage 1 -> Stage 2 candidates (sorted by volume_id, rel_path for sequential HDD sweeping)
    with db.connect() as conn:
        if volume_id and not cross_drive:
            size_rows = conn.execute(
                """
                SELECT id, volume_id, rel_path, size
                FROM files
                WHERE volume_id = ? AND size >= ? AND partial_hash IS NULL
                  AND size IN (
                      SELECT size FROM files WHERE volume_id = ? AND size >= ?
                      GROUP BY size HAVING COUNT(*) > 1
                  )
                ORDER BY volume_id, rel_path
                """,
                (volume_id, min_bytes, volume_id, min_bytes),
            ).fetchall()
        else:
            size_rows = conn.execute(
                """
                SELECT id, volume_id, rel_path, size
                FROM files
                WHERE size >= ? AND partial_hash IS NULL
                  AND size IN (
                      SELECT size FROM files WHERE size >= ?
                      GROUP BY size HAVING COUNT(*) > 1
                  )
                ORDER BY volume_id, rel_path
                """,
                (min_bytes, min_bytes),
            ).fetchall()

    partial_computed, _ = _hash_candidates(
        size_rows, vol_map, settings, "partial", db, progress_cb, cancel_event,
    )

    # Stage 2 -> Stage 3 full hash candidates
    with db.connect() as conn:
        if volume_id and not cross_drive:
            full_rows = conn.execute(
                """
                SELECT id, volume_id, rel_path, size
                FROM files
                WHERE volume_id = ? AND size >= ? AND partial_hash IS NOT NULL AND full_hash IS NULL
                  AND (size || ':' || partial_hash) IN (
                      SELECT size || ':' || partial_hash
                      FROM files
                      WHERE volume_id = ? AND size >= ? AND partial_hash IS NOT NULL
                      GROUP BY size, partial_hash HAVING COUNT(*) > 1
                  )
                ORDER BY volume_id, rel_path
                """,
                (volume_id, min_bytes, volume_id, min_bytes),
            ).fetchall()
        else:
            full_rows = conn.execute(
                """
                SELECT id, volume_id, rel_path, size
                FROM files
                WHERE size >= ? AND partial_hash IS NOT NULL AND full_hash IS NULL
                  AND (size || ':' || partial_hash) IN (
                      SELECT size || ':' || partial_hash
                      FROM files
                      WHERE size >= ? AND partial_hash IS NOT NULL
                      GROUP BY size, partial_hash HAVING COUNT(*) > 1
                  )
                ORDER BY volume_id, rel_path
                """,
                (min_bytes, min_bytes),
            ).fetchall()

    full_computed, _ = _hash_candidates(
        full_rows, vol_map, settings, "full", db, progress_cb, cancel_event,
    )

    return {"partial_hashed": partial_computed, "full_hashed": full_computed}


def query_duplicate_groups(
    db: CatalogDB,
    settings: CleanerSettings,
    volume_id: str | None = None,
    cross_drive: bool = True,
    hide_system_libs: bool | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Return paginated exact duplicate groups sorted by recoverable bytes descending."""
    vol_map = {v["volume_id"]: v for v in db.list_volumes()}
    hide_sys = settings.hide_system_libraries if hide_system_libs is None else bool(hide_system_libs)
    wl_hashes = set(settings.whitelisted_hashes or [])

    ext_clause = ""
    if hide_sys and SYSTEM_LIB_EXTENSIONS:
        ext_list = ",".join(f"'{e}'" for e in sorted(SYSTEM_LIB_EXTENSIONS))
        ext_clause = f"AND LOWER(ext) NOT IN ({ext_list})"

    with db.connect() as conn:
        if volume_id and not cross_drive:
            group_sql = f"""
                SELECT full_hash, MAX(size) AS file_size, COUNT(*) AS cnt,
                       (COUNT(*) - 1) * MAX(size) AS wasted_bytes
                FROM files
                WHERE volume_id = ? AND full_hash IS NOT NULL {ext_clause}
                GROUP BY full_hash
                HAVING COUNT(*) > 1
                ORDER BY wasted_bytes DESC
            """
            groups_raw = conn.execute(group_sql, (volume_id,)).fetchall()
        elif volume_id and cross_drive:
            group_sql = f"""
                SELECT full_hash, MAX(size) AS file_size, COUNT(*) AS cnt,
                       (COUNT(*) - 1) * MAX(size) AS wasted_bytes
                FROM files
                WHERE full_hash IS NOT NULL {ext_clause}
                  AND full_hash IN (
                      SELECT DISTINCT full_hash FROM files
                      WHERE volume_id = ? AND full_hash IS NOT NULL {ext_clause}
                  )
                GROUP BY full_hash
                HAVING COUNT(*) > 1
                ORDER BY wasted_bytes DESC
            """
            groups_raw = conn.execute(group_sql, (volume_id,)).fetchall()
        else:
            group_sql = f"""
                SELECT full_hash, MAX(size) AS file_size, COUNT(*) AS cnt,
                       (COUNT(*) - 1) * MAX(size) AS wasted_bytes
                FROM files
                WHERE full_hash IS NOT NULL {ext_clause}
                GROUP BY full_hash
                HAVING COUNT(*) > 1
                ORDER BY wasted_bytes DESC
            """
            groups_raw = conn.execute(group_sql).fetchall()

        filtered_raw = [g for g in groups_raw if g["full_hash"] not in wl_hashes]
        hashes = [g["full_hash"] for g in filtered_raw]
        items_by_hash: dict[str, list[dict[str, Any]]] = {h: [] for h in hashes}

        # Fetch members in chunks of 500 hashes (SQLite parameter limit safe)
        for i in range(0, len(hashes), 500):
            chunk = hashes[i:i + 500]
            placeholders = ",".join("?" for _ in chunk)
            where_vol = "AND volume_id = ?" if (volume_id and not cross_drive) else ""
            params: list[Any] = list(chunk)
            if volume_id and not cross_drive:
                params.append(volume_id)
            item_rows = conn.execute(
                f"""
                SELECT id, volume_id, rel_path, filename, ext, category, size, mtime_ns, full_hash
                FROM files
                WHERE full_hash IN ({placeholders}) {where_vol}
                ORDER BY mtime_ns ASC
                """,
                params,
            ).fetchall()

            for r in item_rows:
                d = dict(r)
                v = vol_map.get(d["volume_id"], {})
                d["volume_label"] = v.get("label", d["volume_id"])
                d["root_path"] = v.get("root_path", "")
                d["is_online"] = bool(v.get("is_online", False))
                d["full_path"] = str(Path(d["root_path"]) / d["rel_path"]) if d["root_path"] else d["rel_path"]
                if is_whitelisted_path(d["full_path"], d["rel_path"], settings):
                    continue
                if hide_sys and is_system_or_library_file(d["full_path"], d["ext"]):
                    continue
                d["keeper_score"] = score_keeper(d, settings)
                items_by_hash[d["full_hash"]].append(d)

    all_groups: list[dict[str, Any]] = []
    for g in filtered_raw:
        members = items_by_hash.get(g["full_hash"], [])
        if len(members) < 2:
            continue
        if volume_id and not any(m["volume_id"] == volume_id for m in members):
            continue
        members.sort(key=lambda m: (-m["keeper_score"], m["mtime_ns"]))
        for idx, m in enumerate(members):
            m["recommended_action"] = "keep" if idx == 0 else "duplicate"
        all_groups.append({
            "full_hash": g["full_hash"],
            "file_size": g["file_size"],
            "count": len(members),
            "wasted_bytes": (len(members) - 1) * g["file_size"],
            "suggested_whitelist_folder": detect_smart_whitelist_folder(members[0]["full_path"]),
            "items": members,
        })

    total_wasted = sum(g["wasted_bytes"] for g in all_groups)
    paged = all_groups[offset: offset + limit]

    return {
        "total_groups": len(all_groups),
        "total_wasted_bytes": total_wasted,
        "hide_system_libs": hide_sys,
        "groups": paged,
    }
