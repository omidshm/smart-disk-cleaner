"""Explainable 0-100 Trash / Obsolescence / Re-downloadable ranking engine."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from config import (
    CAMERA_PREFIXES,
    CLUTTER_PATH_TOKENS,
    PROTECTED_PATH_TOKENS,
    CleanerSettings,
)
from core.catalog import CatalogDB
from core.similarity import parse_version_and_stem
from core.whitelist import is_system_or_library_file, is_whitelisted_path

INSTALLER_HINT_REGEX = re.compile(
    r"(setup|install|installer|update|updater|redist|vcredist|driver|patch|crack|repack|portable)",
    re.IGNORECASE,
)
PUBLIC_OS_ISO_REGEX = re.compile(
    r"(windows|win10|win11|ubuntu|debian|fedora|kali|mint|arch|manjaro|hiren|ventoy)",
    re.IGNORECASE,
)


def compute_trash_score(
    row: dict[str, Any],
    superseded_ids: set[int],
    now_ts: float,
    settings: CleanerSettings,
) -> tuple[int, list[str]]:
    """Compute an explainable 0-100 score indicating likelihood that a file is disposable."""
    score = 0
    reasons: list[str] = []

    category = row["category"]
    ext = row["ext"].lower()
    filename = row["filename"]
    name_low = filename.lower()
    rel_low = row["rel_path"].lower()
    size = int(row["size"])
    age_years = max(0.0, (now_ts - (row["mtime_ns"] / 1e9)) / (365.25 * 86400))

    # 1. Pure OS/App junk or 0-byte files
    if size == 0:
        return (95, ["0-byte empty file (+95)"])
    if category == "junk":
        return (92, ["OS/App temp or junk artifact (+92)"])

    # 2. Valuable protection & system/library guardrails
    if is_whitelisted_path(rel_low, rel_low, settings):
        return (0, ["Inside protected/whitelisted folder"])
    if settings.hide_system_libraries and is_system_or_library_file(rel_low, ext):
        return (0, ["System/SDK library artifact"])

    if category in ("image", "raw_image", "video") and name_low.startswith(CAMERA_PREFIXES):
        score -= 50
        reasons.append("Camera original naming (-50)")
    if any(tok in rel_low for tok in PROTECTED_PATH_TOKENS):
        score -= 35
        reasons.append("Valuable folder context (-35)")

    # 3. Re-downloadable software/packages/ISOs
    if ext in (".apk", ".xapk", ".apks"):
        score += 40
        reasons.append("Android APK package (+40)")
    elif ext in (".msi", ".deb", ".dmg", ".cab"):
        score += 38
        reasons.append("Software installer package (+38)")
    elif ext == ".exe" and INSTALLER_HINT_REGEX.search(name_low):
        score += 38
        reasons.append("Installer/Setup executable (+38)")
    elif ext == ".iso":
        if PUBLIC_OS_ISO_REGEX.search(name_low):
            score += 42
            reasons.append("Public OS/utility ISO (+42)")
        else:
            score += 22
            reasons.append("Disc image ISO (+22)")

    # 4. Redundant archive sitting next to extracted folder
    if category == "archive" and row.get("has_extracted_sibling"):
        score += 35
        reasons.append("Archive has extracted folder next to it (+35)")

    # 5. Superseded by newer version
    if row["id"] in superseded_ids:
        score += 28
        reasons.append("Superseded by newer version (+28)")

    # 6. Clutter path context
    if any(tok in rel_low for tok in CLUTTER_PATH_TOKENS):
        score += 18
        reasons.append("Inside Downloads/Temp/Clutter folder (+18)")

    # 7. Age staleness (weighted more strongly for installers/archives/logs)
    if age_years >= 4.0:
        pts = 24 if category in ("installer", "archive", "other") else 10
        score += pts
        reasons.append(f"Untouched > {int(age_years)} yrs (+{pts})")
    elif age_years >= 2.0:
        pts = 15 if category in ("installer", "archive", "other") else 5
        score += pts
        reasons.append(f"Untouched > 2 yrs (+{pts})")

    # 8. Oversized log files
    if ext == ".log" and size >= 20 * 1024 * 1024:
        score += 45
        reasons.append("Large log file >= 20 MB (+45)")

    clamped = max(0, min(100, score))
    return clamped, reasons


def refresh_trash_scores(
    db: CatalogDB,
    settings: CleanerSettings,
    volume_id: str | None = None,
) -> int:
    """Recompute trash_score and trash_reasons in SQLite for indexed files."""
    now_ts = time.time()

    with db.connect() as conn:
        vol_clause = "WHERE volume_id = ?" if volume_id else ""
        params = (volume_id,) if volume_id else ()
        rows = conn.execute(
            f"""
            SELECT id, volume_id, rel_path, filename, ext, category, size, mtime_ns, has_extracted_sibling
            FROM files
            {vol_clause}
            """,
            params,
        ).fetchall()

    # Identify superseded file IDs via version grouping
    family_map: dict[tuple[str, str, str], list[tuple[tuple[int, ...], int, int]]] = {}
    for r in rows:
        if r["category"] not in ("installer", "archive", "document", "other"):
            continue
        norm_stem, ver_tuple, variant_key = parse_version_and_stem(r["filename"])
        if len(norm_stem) < 3:
            continue
        key = (r["ext"].lower(), variant_key, norm_stem)
        family_map.setdefault(key, []).append((ver_tuple, int(r["mtime_ns"]), int(r["id"])))

    superseded_ids: set[int] = set()
    for items in family_map.values():
        if len(items) < 2:
            continue
        items.sort(key=lambda x: (x[0], x[1]), reverse=True)
        for _, _, fid in items[1:]:
            superseded_ids.add(fid)

    updates: list[tuple[int, str, int]] = []
    for r in rows:
        d = dict(r)
        score, reasons = compute_trash_score(d, superseded_ids, now_ts, settings)
        updates.append((score, json.dumps(reasons), d["id"]))

    db.executemany_write(
        "UPDATE files SET trash_score = ?, trash_reasons = ? WHERE id = ?",
        updates,
    )
    return len(updates)


def query_trash_candidates(
    db: CatalogDB,
    volume_id: str | None = None,
    min_score: int = 40,
    settings: CleanerSettings | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Return paginated high-score trash candidates ordered by score * size impact."""
    cfg = settings or CleanerSettings()
    vol_map = {v["volume_id"]: v for v in db.list_volumes()}
    where = "WHERE trash_score >= ?"
    params: list[Any] = [min_score]
    if volume_id:
        where += " AND volume_id = ?"
        params.append(volume_id)

    with db.connect() as conn:
        rows = conn.execute(
            f"""
            SELECT id, volume_id, rel_path, filename, ext, category, size, mtime_ns,
                   trash_score, trash_reasons
            FROM files
            {where}
            ORDER BY (trash_score * CAST(size AS REAL)) DESC, trash_score DESC
            """,
            params,
        ).fetchall()

    items: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        v = vol_map.get(d["volume_id"], {})
        d["volume_label"] = v.get("label", d["volume_id"])
        d["root_path"] = v.get("root_path", "")
        d["is_online"] = bool(v.get("is_online", False))
        d["full_path"] = str(Path(d["root_path"]) / d["rel_path"]) if d["root_path"] else d["rel_path"]
        if is_whitelisted_path(d["full_path"], d["rel_path"], cfg):
            continue
        if cfg.hide_system_libraries and is_system_or_library_file(d["full_path"], d["ext"]):
            continue
        d["reasons"] = json.loads(d.pop("trash_reasons", "[]"))
        items.append(d)

    total_bytes = sum(int(it["size"]) for it in items)
    return {
        "total_items": len(items),
        "total_bytes": total_bytes,
        "items": items[offset: offset + limit],
    }
