"""Smarter duplicate finder: name similarity and semantic version grouping."""

from __future__ import annotations

import difflib
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from config import CleanerSettings
from core.catalog import CatalogDB
from core.whitelist import detect_smart_whitelist_folder, is_system_or_library_file, is_whitelisted_path

VARIANT_TOKENS = (
    "arm64-v8a", "armeabi-v7a", "arm64", "armeabi",
    "x86_64", "amd64", "win64", "win32", "x64", "x86",
    "universal", "portable", "noarch",
)

VERSION_REGEX = re.compile(
    r"(?:^|[_\-\s\.])v?(\d+(?:\.\d+){1,4})(?:[_\-\.]?(?:alpha|beta|rc|rev|r|b)\d*)?(?=$|[_\-\s\.\(])",
    re.IGNORECASE,
)
DATE_REGEX = re.compile(r"(?:^|[_\-\s])(20\d{2}[_\-]?(?:0[1-9]|1[0-2])[_\-]?(?:0[1-9]|[12]\d|3[01]))(?=$|[_\-\s\.])")
BUILD_REGEX = re.compile(r"(?:^|[_\-\s])(?:build|rev|r)[_\-]?(\d{2,6})(?=$|[_\-\s\.])", re.IGNORECASE)
COPY_SUFFIX_REGEX = re.compile(r"(?:\(\d+\)|copy of| - copy|_copy|_final|_signed|_mod)", re.IGNORECASE)


def parse_version_and_stem(filename: str) -> tuple[str, tuple[int, ...], str]:
    """Return (normalized_stem, version_tuple, variant_key) for smart family grouping."""
    p = Path(filename)
    stem = p.stem.lower()
    variants: list[str] = []

    for vt in VARIANT_TOKENS:
        if re.search(rf"(?:^|[_\-\s\.]){re.escape(vt)}(?=$|[_\-\s\.])", stem):
            variants.append(vt)
            stem = re.sub(rf"(?:^|[_\-\s\.]){re.escape(vt)}(?=$|[_\-\s\.])", " ", stem)

    version_tuple: tuple[int, ...] = ()
    v_match = VERSION_REGEX.search(stem)
    if v_match:
        version_tuple = tuple(int(part) for part in v_match.group(1).split("."))
        stem = VERSION_REGEX.sub(" ", stem)
    else:
        b_match = BUILD_REGEX.search(stem)
        if b_match:
            version_tuple = (int(b_match.group(1)),)
            stem = BUILD_REGEX.sub(" ", stem)

    d_match = DATE_REGEX.search(stem)
    if d_match:
        digits = re.sub(r"\D", "", d_match.group(1))
        if not version_tuple and digits:
            version_tuple = (int(digits),)
        stem = DATE_REGEX.sub(" ", stem)

    stem = COPY_SUFFIX_REGEX.sub(" ", stem)
    norm_stem = re.sub(r"[^a-z0-9]+", " ", stem).strip()
    variant_key = "|".join(sorted(set(variants)))
    return norm_stem, version_tuple, variant_key


def find_similar_version_groups(
    db: CatalogDB,
    volume_id: str | None = None,
    categories: tuple[str, ...] = ("installer", "archive", "document", "other"),
    min_size_bytes: int = 64 * 1024,
    settings: CleanerSettings | None = None,
    hide_system_libs: bool | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Group files with matching normalized names or >=88% fuzzy name similarity to spot superseded versions."""
    cfg = settings or CleanerSettings()
    hide_sys = cfg.hide_system_libraries if hide_system_libs is None else bool(hide_system_libs)
    wl_sim_keys = set(cfg.whitelisted_similar_keys or [])
    vol_map = {v["volume_id"]: v for v in db.list_volumes()}
    placeholders = ",".join("?" for _ in categories)
    params: list[Any] = list(categories) + [min_size_bytes]
    vol_filter = ""
    if volume_id:
        vol_filter = "AND volume_id = ?"
        params.append(volume_id)

    with db.connect() as conn:
        rows = conn.execute(
            f"""
            SELECT id, volume_id, rel_path, filename, ext, category, size, mtime_ns, full_hash
            FROM files
            WHERE category IN ({placeholders}) AND size >= ? {vol_filter}
            ORDER BY size DESC
            LIMIT 50000
            """,
            params,
        ).fetchall()

    # Exact normalized stem buckets
    buckets: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    singles: list[tuple[tuple[str, str, str], dict[str, Any]]] = []

    for r in rows:
        d = dict(r)
        norm_stem, ver_tuple, variant_key = parse_version_and_stem(d["filename"])
        if len(norm_stem) < 3:
            continue
        v = vol_map.get(d["volume_id"], {})
        d["volume_label"] = v.get("label", d["volume_id"])
        d["root_path"] = v.get("root_path", "")
        d["is_online"] = bool(v.get("is_online", False))
        d["full_path"] = str(Path(d["root_path"]) / d["rel_path"]) if d["root_path"] else d["rel_path"]
        if is_whitelisted_path(d["full_path"], d["rel_path"], cfg):
            continue
        if hide_sys and is_system_or_library_file(d["full_path"], d["ext"]):
            continue
        d["norm_stem"] = norm_stem
        d["version_tuple"] = ver_tuple
        d["version_str"] = ".".join(str(x) for x in ver_tuple) if ver_tuple else ""
        d["variant_key"] = variant_key
        key = (d["ext"].lower(), variant_key, norm_stem)
        buckets[key].append(d)

    # Fuzzy merge remaining singletons sharing ext + variant + first-3-char prefix
    prefix_singletons: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for key, items in list(buckets.items()):
        if len(items) == 1:
            ext, variant_key, norm_stem = key
            prefix_singletons[(ext, variant_key, norm_stem[:3])].append(items[0])

    fuzzy_groups: list[list[dict[str, Any]]] = []
    for _, cand_list in prefix_singletons.items():
        if len(cand_list) < 2 or len(cand_list) > 80:
            continue
        used: set[int] = set()
        for i, base in enumerate(cand_list):
            if i in used:
                continue
            cluster = [base]
            for j in range(i + 1, len(cand_list)):
                if j in used:
                    continue
                other = cand_list[j]
                ratio = difflib.SequenceMatcher(None, base["norm_stem"], other["norm_stem"]).ratio()
                if ratio >= 0.88:
                    cluster.append(other)
                    used.add(j)
            if len(cluster) >= 2:
                used.add(i)
                fuzzy_groups.append(cluster)

    candidate_groups: list[list[dict[str, Any]]] = [
        items for items in buckets.values() if len(items) >= 2
    ] + fuzzy_groups

    final_groups: list[dict[str, Any]] = []
    for members in candidate_groups:
        # Exclude pure exact-byte duplicates (handled in Exact Duplicates tab)
        distinct_signatures = {
            m["full_hash"] or f"size:{m['size']}:name:{m['filename']}" for m in members
        }
        if len(distinct_signatures) < 2:
            continue

        # Newest version first (version tuple, then mtime_ns, then size)
        members.sort(key=lambda m: (m["version_tuple"], m["mtime_ns"], m["size"]), reverse=True)
        for idx, m in enumerate(members):
            m["recommended_action"] = "keep_newest" if idx == 0 else "superseded"

        superseded_bytes = sum(m["size"] for m in members[1:])
        fam_key = f"{members[0]['ext'].lower()}:{members[0]['variant_key']}:{members[0]['norm_stem']}"
        if fam_key in wl_sim_keys:
            continue
        final_groups.append({
            "family_key": fam_key,
            "family_name": members[0]["norm_stem"],
            "ext": members[0]["ext"],
            "variant": members[0]["variant_key"],
            "count": len(members),
            "reclaimable_bytes": superseded_bytes,
            "suggested_whitelist_folder": detect_smart_whitelist_folder(members[0]["full_path"]),
            "items": members,
        })

    final_groups.sort(key=lambda g: g["reclaimable_bytes"], reverse=True)
    total_reclaimable = sum(g["reclaimable_bytes"] for g in final_groups)
    paged = final_groups[offset: offset + limit]

    return {
        "total_groups": len(final_groups),
        "total_reclaimable_bytes": total_reclaimable,
        "groups": paged,
    }
