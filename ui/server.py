"""Lightweight multi-threaded local HTTP server and JSON API for Smart Disk Cleaner."""

from __future__ import annotations

import csv
import io
import json
import logging
import mimetypes
import os
import shutil
import string
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from config import DEFAULT_DB_PATH, DEFAULT_UI_PORT, QUARANTINE_DIR_NAME, CleanerSettings
from core.catalog import (
    CatalogDB,
    get_physical_disk_hardware_map,
    get_physical_disk_number,
    get_volume_info,
)
from core.diagnostics import collect_disk_diagnostics
from core.duplicates import query_duplicate_groups, run_duplicate_hashing
from core.image_analyzer import query_image_candidates
from core.image_encoder import compress_single_image
from core.logger import get_logger, setup_logging
from core.power import abort_windows_shutdown, run_full_scan_pipeline, schedule_windows_shutdown
from core.safety import (
    classify_action_state,
    dispose_original,
    get_quarantine_usage_bytes,
    purge_oldest_quarantine,
    replace_with_hardlink,
    restore_action,
    restore_quarantine_item,
)
from core.similarity import find_similar_version_groups
from core.thumbs import get_or_create_thumb
from core.trash_ranker import query_trash_candidates
from core.video_analyzer import query_video_candidates
from core.video_encoder import encode_single_video

STATIC_DIR = Path(__file__).resolve().parent / "static"


def _job_produced_work(job_type: str, res: Any) -> bool:
    if not isinstance(res, dict):
        return True
    if job_type == "scan_queue":
        return int(res.get("completed") or 0) > 0
    if job_type in ("encode_videos", "compress_images"):
        return int(res.get("count") or 0) > 0
    return True


class JobManager:
    """Single active background worker with live progress polling, chaining, and cancellation."""

    def __init__(self, next_job_provider: Any = None, on_all_done: Any = None) -> None:
        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._active: bool = False
        self._next_job_provider = next_job_provider
        self._on_all_done = on_all_done
        self.state: dict[str, Any] = {
            "running": False,
            "job_type": "",
            "phase": "idle",
            "message": "Ready",
            "filename": "",
            "done": 0,
            "total": 0,
            "item_percent": 0.0,
            "percent": 0.0,
            "bytes_saved": 0,
            "started_at": 0.0,
            "last_result": None,
            "error": "",
        }

    def set_next_job_provider(self, provider: Any) -> None:
        with self._lock:
            self._next_job_provider = provider

    def _reset_state_locked(self, job_type: str) -> None:
        self.state = {
            "running": True,
            "job_type": job_type,
            "phase": "starting",
            "message": f"Starting {job_type}...",
            "filename": "",
            "done": 0,
            "total": 0,
            "item_percent": 0.0,
            "percent": 0.0,
            "bytes_saved": 0,
            "started_at": time.time(),
            "last_result": None,
            "error": "",
        }

    def start(self, job_type: str, target_fn: Any) -> bool:
        log = get_logger()
        with self._lock:
            if self._active or (self._thread and self._thread.is_alive()):
                log.warning("[job] Rejected '%s': another job '%s' is already running", job_type, self.state.get("job_type"))
                return False
            self._active = True
            self._cancel_event.clear()
            self._reset_state_locked(job_type)
            log.info("[job] Started '%s'", job_type)

            def runner(initial_type: str = job_type, initial_fn: Any = target_fn) -> None:
                cur_type = initial_type
                cur_fn = initial_fn
                any_succeeded = False
                while True:
                    try:
                        res = cur_fn(self._update, self._cancel_event)
                        with self._lock:
                            was_cancelled = self._cancel_event.is_set()
                            if not was_cancelled and _job_produced_work(cur_type, res):
                                any_succeeded = True
                            nxt = self._next_job_provider() if (not was_cancelled and self._next_job_provider) else None
                            if nxt:
                                cur_type, cur_fn = nxt
                                self._reset_state_locked(cur_type)
                                log.info("[job] Chaining queued job '%s'", cur_type)
                                continue
                            if self._on_all_done:
                                self._on_all_done(was_cancelled, any_succeeded)
                            self._active = False
                            self._thread = None
                            self.state["running"] = False
                            self.state["phase"] = "cancelled" if was_cancelled else "completed"
                            self.state["percent"] = 100.0 if not was_cancelled else self.state["percent"]
                            self.state["item_percent"] = 100.0 if not was_cancelled else self.state.get("item_percent", 0.0)
                            self.state["last_result"] = res
                            self.state["message"] = "Cancelled" if was_cancelled else "Completed"
                        log.info("[job] Finished '%s' (%s)", cur_type, self.state["phase"])
                        return
                    except Exception as exc:
                        log.exception("[job] Failed '%s': %s", cur_type, exc)
                        with self._lock:
                            was_cancelled = self._cancel_event.is_set()
                            nxt = self._next_job_provider() if (not was_cancelled and self._next_job_provider) else None
                            if nxt:
                                cur_type, cur_fn = nxt
                                self._reset_state_locked(cur_type)
                                log.info("[job] Chaining queued job '%s' after error", cur_type)
                                continue
                            if self._on_all_done:
                                self._on_all_done(was_cancelled, any_succeeded)
                            self._active = False
                            self._thread = None
                            self.state["running"] = False
                            self.state["phase"] = "error"
                            self.state["error"] = str(exc)
                            self.state["message"] = f"Error: {exc}"
                        return

            self._thread = threading.Thread(target=runner, daemon=True)
            self._thread.start()
            return True

    def _update(self, patch: dict[str, Any]) -> None:
        with self._lock:
            self.state.update(patch)
            total = int(self.state.get("total") or 0)
            done = int(self.state.get("done") or 0)
            item_pct = float(self.state.get("item_percent") or 0.0)
            if "percent" not in patch and total > 0:
                self.state["percent"] = round(min(100.0, (done + item_pct / 100.0) / total * 100.0), 1)

    def cancel(self) -> None:
        get_logger().info("[job] Cancellation requested")
        self._cancel_event.set()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self.state)


def list_mounted_drives() -> dict[str, Any]:
    drives: list[dict[str, Any]] = []
    hw_map = get_physical_disk_hardware_map()
    if os.name == "nt":
        for letter in string.ascii_uppercase:
            root = Path(f"{letter}:\\")
            if root.exists():
                try:
                    vol = get_volume_info(root)
                    hw = hw_map.get(vol.physical_disk, {}) if vol.physical_disk is not None else {}
                    drives.append({
                        "path": str(root),
                        "letter": f"{letter}:",
                        "volume_label": vol.label,
                        "volume_id": vol.volume_id,
                        "fs_type": vol.fs_type,
                        "total_bytes": vol.total_bytes,
                        "free_bytes": vol.free_bytes,
                        "used_bytes": max(0, vol.total_bytes - vol.free_bytes),
                        "physical_disk": vol.physical_disk,
                        "media_type": vol.media_type or "Disk",
                        "disk_model": vol.disk_model or hw.get("model", ""),
                        "bus_type": hw.get("bus_type", ""),
                    })
                except OSError:
                    pass

    groups_map: dict[str, dict[str, Any]] = {}
    for d in drives:
        pd = d["physical_disk"]
        key = f"disk:{pd}" if pd is not None else f"other:{d['letter']}"
        if key not in groups_map:
            groups_map[key] = {
                "key": key,
                "physical_disk": pd,
                "media_type": d["media_type"],
                "disk_model": d["disk_model"],
                "bus_type": d["bus_type"],
                "total_bytes": 0,
                "free_bytes": 0,
                "partitions": [],
            }
        g = groups_map[key]
        g["total_bytes"] += d["total_bytes"]
        g["free_bytes"] += d["free_bytes"]
        g["partitions"].append(d)

    physical_groups = sorted(
        groups_map.values(),
        key=lambda g: (0 if g["media_type"] == "SSD" else 1, g["physical_disk"] if g["physical_disk"] is not None else 999),
    )
    return {"drives": drives, "physical_groups": physical_groups}


class ScanQueueManager:
    """Thread-safe queue of drives/folders to scan sequentially with optional auto-shutdown."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.items: list[dict[str, Any]] = []
        self.armed: bool = False
        self.run_options: dict[str, Any] = {
            "cross_drive": True,
            "probe_media": True,
            "parallel_physical_disks": False,
        }
        self.shutdown_after: bool = False
        self.shutdown_scheduled: bool = False
        self.shutdown_message: str = ""

    def add_paths(
        self,
        paths: list[str],
        cross_drive: bool | None = None,
        probe_media: bool | None = None,
        auto_start: bool = False,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        added: list[dict[str, Any]] = []
        rejected: list[str] = []
        with self._lock:
            active_by_norm = {
                str(Path(it["path"]).resolve()).lower(): it
                for it in self.items
                if it["status"] in ("pending", "running")
            }
            for raw in paths:
                raw_s = str(raw or "").strip()
                if not raw_s:
                    continue
                p = Path(raw_s)
                if not p.exists():
                    rejected.append(raw_s)
                    continue
                norm_key = str(p.resolve()).lower()
                existing = active_by_norm.get(norm_key)
                if existing is not None:
                    if auto_start and existing["status"] == "pending":
                        existing["auto_start"] = True
                        if cross_drive is not None:
                            existing["cross_drive"] = cross_drive
                        if probe_media is not None:
                            existing["probe_media"] = probe_media
                    continue
                entry = {
                    "id": uuid.uuid4().hex[:10],
                    "path": str(p),
                    "status": "pending",
                    "message": "Queued",
                    "files_scanned": 0,
                    "cross_drive": cross_drive,
                    "probe_media": probe_media,
                    "auto_start": bool(auto_start),
                }
                self.items.append(entry)
                active_by_norm[norm_key] = entry
                added.append(dict(entry))
        return added, rejected

    def arm(self, cross_drive: bool = True, probe_media: bool = True, parallel_disks: bool = False) -> None:
        with self._lock:
            self.armed = True
            self.run_options = {
                "cross_drive": bool(cross_drive),
                "probe_media": bool(probe_media),
                "parallel_physical_disks": bool(parallel_disks),
            }

    def disarm(self) -> None:
        with self._lock:
            self.armed = False

    def get_run_options(self) -> dict[str, Any]:
        with self._lock:
            return dict(self.run_options)

    def has_runnable(self) -> bool:
        with self._lock:
            for it in self.items:
                if it["status"] == "pending" and (self.armed or it.get("auto_start")):
                    return True
            return False

    def remove(self, item_id: str) -> bool:
        with self._lock:
            before = len(self.items)
            self.items = [it for it in self.items if not (it["id"] == item_id and it["status"] != "running")]
            return len(self.items) < before

    def clear_non_running(self) -> None:
        with self._lock:
            self.items = [it for it in self.items if it["status"] == "running"]

    def pop_next_pending(self, only_runnable: bool = False) -> dict[str, Any] | None:
        with self._lock:
            for it in self.items:
                if it["status"] == "pending" and (not only_runnable or self.armed or it.get("auto_start")):
                    it["status"] = "running"
                    it["message"] = "Scanning..."
                    return dict(it)
            return None

    def mark_item(self, item_id: str, status: str, message: str = "", files_scanned: int = 0) -> None:
        with self._lock:
            for it in self.items:
                if it["id"] == item_id:
                    it["status"] = status
                    it["message"] = message
                    it["files_scanned"] = files_scanned
                    break

    def cancel_pending(self) -> None:
        with self._lock:
            for it in self.items:
                if it["status"] in ("pending", "running"):
                    it["status"] = "cancelled"
                    it["message"] = "Cancelled"
            self.armed = False
            self.shutdown_after = False

    def set_shutdown_after(self, enabled: bool) -> None:
        with self._lock:
            self.shutdown_after = bool(enabled)

    def set_shutdown_result(self, scheduled: bool, message: str) -> None:
        with self._lock:
            self.shutdown_scheduled = scheduled
            self.shutdown_message = message

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "items": [dict(it) for it in self.items],
                "pending_count": sum(1 for it in self.items if it["status"] == "pending"),
                "armed": self.armed,
                "shutdown_after": self.shutdown_after,
                "shutdown_scheduled": self.shutdown_scheduled,
                "shutdown_message": self.shutdown_message,
            }


class EncodeQueueManager:
    """Thread-safe queue of media encode/compress items, each retaining its own settings."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self._lock = threading.Lock()
        self.items: list[dict[str, Any]] = []

    def add_items(self, entries: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
        added: list[dict[str, Any]] = []
        skipped = 0
        with self._lock:
            has_active = any(it["status"] in ("pending", "running") for it in self.items)
            if not has_active:
                self.items = []
            active_fids = {it["file_id"] for it in self.items if it["status"] in ("pending", "running")}
            for raw in entries:
                fid = int(raw["file_id"])
                if fid in active_fids:
                    skipped += 1
                    continue
                entry = {
                    "id": uuid.uuid4().hex[:10],
                    "file_id": fid,
                    "filename": str(raw.get("filename") or f"file#{fid}"),
                    "rel_path": str(raw.get("rel_path") or ""),
                    "settings": dict(raw.get("settings") or {}),
                    "status": "pending",
                    "message": "Queued",
                    "reason": "",
                    "bytes_saved": 0,
                }
                self.items.append(entry)
                active_fids.add(fid)
                added.append(dict(entry))
        return added, skipped

    def pending_count(self) -> int:
        with self._lock:
            return sum(1 for it in self.items if it["status"] == "pending")

    def pop_next_pending(self) -> dict[str, Any] | None:
        with self._lock:
            for it in self.items:
                if it["status"] == "pending":
                    it["status"] = "running"
                    it["message"] = "Encoding..." if self.kind == "video" else "Compressing..."
                    return dict(it)
            return None

    def mark_item(
        self,
        item_id: str,
        status: str,
        message: str = "",
        bytes_saved: int = 0,
        reason: str = "",
    ) -> None:
        with self._lock:
            for it in self.items:
                if it["id"] == item_id:
                    it["status"] = status
                    it["message"] = message
                    it["bytes_saved"] = int(bytes_saved or 0)
                    it["reason"] = reason
                    break

    def remove(self, item_id: str) -> bool:
        with self._lock:
            before = len(self.items)
            self.items = [it for it in self.items if not (it["id"] == item_id and it["status"] != "running")]
            return len(self.items) < before

    def clear_non_running(self) -> None:
        with self._lock:
            self.items = [it for it in self.items if it["status"] == "running"]

    def cancel_pending(self) -> None:
        with self._lock:
            for it in self.items:
                if it["status"] in ("pending", "running"):
                    it["status"] = "cancelled"
                    it["message"] = "Cancelled"

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            pending = sum(1 for it in self.items if it["status"] == "pending")
            running = sum(1 for it in self.items if it["status"] == "running")
            done = sum(1 for it in self.items if it["status"] in ("done", "skipped", "error", "cancelled"))
            return {
                "kind": self.kind,
                "items": [dict(it) for it in self.items],
                "pending_count": pending,
                "running_count": running,
                "done_count": done,
                "total_count": len(self.items),
            }


class AppContext:
    def __init__(self, db_path: Path = DEFAULT_DB_PATH, dry_run_power: bool = False) -> None:
        self.db = CatalogDB(db_path)
        self.settings = CleanerSettings.load()
        setup_logging(self.settings.debug_logs)
        self.queue = ScanQueueManager()
        self.video_queue = EncodeQueueManager("video")
        self.image_queue = EncodeQueueManager("image")
        self.jobs = JobManager(
            next_job_provider=self._next_queued_job,
            on_all_done=self._on_all_jobs_done,
        )
        self.dry_run_power = dry_run_power

    def _next_queued_job(self) -> tuple[str, Any] | None:
        if self.queue.has_runnable():
            return ("scan_queue", self.run_scan_queue)
        if self.video_queue.pending_count() > 0:
            return ("encode_videos", self.run_video_queue)
        if self.image_queue.pending_count() > 0:
            return ("compress_images", self.run_image_queue)
        return None

    def _on_all_jobs_done(self, was_cancelled: bool, any_succeeded: bool) -> None:
        if was_cancelled or not any_succeeded:
            return
        if not self.queue.snapshot()["shutdown_after"]:
            return
        self.db.checkpoint()
        ok, msg = schedule_windows_shutdown(delay_seconds=60, dry_run=self.dry_run_power)
        self.queue.set_shutdown_result(ok, msg)
        get_logger().info("[power] %s", msg)

    def run_scan_queue(self, update: Any, cancel_ev: threading.Event) -> dict[str, Any]:
        log = get_logger()
        opts = self.queue.get_run_options()
        default_cross = bool(opts.get("cross_drive", True))
        default_probe = bool(opts.get("probe_media", True))
        parallel_disks = bool(opts.get("parallel_physical_disks", self.settings.parallel_physical_disks))
        results: list[dict[str, Any]] = []
        completed = 0
        progress_lock = threading.Lock()

        try:
            if parallel_disks:
                lanes: dict[str, list[dict[str, Any]]] = {}
                while True:
                    it = self.queue.pop_next_pending(only_runnable=True)
                    if not it:
                        break
                    pd = get_physical_disk_number(it["path"])
                    lane_key = f"disk:{pd}" if pd is not None else f"path:{Path(it['path']).drive or it['path']}"
                    lanes.setdefault(lane_key, []).append(it)

                total_items = sum(len(v) for v in lanes.values())
                log.info(
                    "[queue] Parallel physical-disk scan started: %d item(s) across %d physical disk lane(s): %s",
                    total_items, len(lanes), {k: [x["path"] for x in v] for k, v in lanes.items()},
                )
                update({
                    "phase": "parallel_queue",
                    "done": 0,
                    "total": total_items,
                    "message": f"Scanning {total_items} item(s) across {len(lanes)} physical disk(s) in parallel...",
                })

                def run_lane(lane_key: str, lane_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
                    nonlocal completed
                    lane_res: list[dict[str, Any]] = []
                    for it in lane_items:
                        if cancel_ev.is_set():
                            self.queue.mark_item(it["id"], "cancelled", "Cancelled")
                            break
                        target = it["path"]
                        item_cross = default_cross if it.get("cross_drive") is None else bool(it["cross_drive"])
                        item_probe = default_probe if it.get("probe_media") is None else bool(it["probe_media"])
                        try:
                            def lane_cb(patch: dict[str, Any], _t: str = target, _lk: str = lane_key) -> None:
                                with progress_lock:
                                    msg = patch.get("message") or patch.get("phase", "scanning")
                                    update({
                                        "phase": patch.get("phase", "scanning"),
                                        "done": completed,
                                        "total": total_items,
                                        "message": f"[{_lk}] {msg}",
                                    })

                            res = run_full_scan_pipeline(
                                target, self.db, self.settings,
                                cross_drive=item_cross, probe_media=item_probe,
                                progress_cb=lane_cb, cancel_event=cancel_ev,
                            )
                            if cancel_ev.is_set():
                                self.queue.mark_item(it["id"], "cancelled", "Cancelled", res.get("files_scanned", 0))
                                break
                            self.queue.mark_item(it["id"], "done", f"{res.get('files_scanned', 0)} files", res.get("files_scanned", 0))
                            with progress_lock:
                                completed += 1
                                update({"done": completed, "total": total_items})
                            lane_res.append({"path": target, **res})
                        except Exception as exc:
                            log.exception("[queue] Lane %s error on %s: %s", lane_key, target, exc)
                            self.queue.mark_item(it["id"], "error", str(exc))
                            lane_res.append({"path": target, "error": str(exc)})
                    return lane_res

                if lanes:
                    with ThreadPoolExecutor(max_workers=max(1, len(lanes))) as pool:
                        futs = [pool.submit(run_lane, k, v) for k, v in lanes.items()]
                        for f in as_completed(futs):
                            results.extend(f.result())

                if not cancel_ev.is_set() and default_cross and completed > 1:
                    update({"phase": "cross_hash", "message": "Finalizing cross-HDD duplicate hashes..."})
                    run_duplicate_hashing(self.db, self.settings, volume_id=None, cross_drive=True, progress_cb=update, cancel_event=cancel_ev)
            else:
                while not cancel_ev.is_set():
                    item = self.queue.pop_next_pending(only_runnable=True)
                    if not item:
                        break
                    target = item["path"]
                    item_cross = default_cross if item.get("cross_drive") is None else bool(item["cross_drive"])
                    item_probe = default_probe if item.get("probe_media") is None else bool(item["probe_media"])
                    q_snap = self.queue.snapshot()
                    total_hint = completed + 1 + q_snap["pending_count"]
                    update({
                        "phase": "queue",
                        "done": completed,
                        "total": total_hint,
                        "message": f"[Queue {completed + 1}/{total_hint}] Scanning {target}...",
                    })
                    try:
                        def sub_progress(patch: dict[str, Any], _t: str = target, _c: int = completed) -> None:
                            rem = self.queue.snapshot()["pending_count"]
                            tot = _c + 1 + rem
                            msg = patch.get("message") or f"{patch.get('phase', 'working')} ({_t})"
                            update({
                                "phase": patch.get("phase", "scanning"),
                                "done": _c,
                                "total": tot,
                                "message": f"[Queue {_c + 1}/{tot}] {msg}",
                            })

                        res = run_full_scan_pipeline(
                            target, self.db, self.settings,
                            cross_drive=item_cross, probe_media=item_probe,
                            progress_cb=sub_progress, cancel_event=cancel_ev,
                        )
                        if cancel_ev.is_set():
                            self.queue.mark_item(item["id"], "cancelled", "Cancelled", res.get("files_scanned", 0))
                            break
                        self.queue.mark_item(
                            item["id"], "done",
                            f"{res.get('files_scanned', 0)} files",
                            res.get("files_scanned", 0),
                        )
                        completed += 1
                        results.append({"path": target, **res})
                    except Exception as exc:
                        log.exception("[queue] Error on %s: %s", target, exc)
                        self.queue.mark_item(item["id"], "error", str(exc))
                        results.append({"path": target, "error": str(exc)})
        finally:
            self.queue.disarm()

        return {"completed": completed, "results": results}

    def start_scan_queue(self) -> bool:
        if not self.queue.has_runnable():
            return False
        self.queue.set_shutdown_result(False, "")
        return self.jobs.start("scan_queue", self.run_scan_queue)

    def lookup_file_labels(self, file_ids: list[int]) -> dict[int, dict[str, str]]:
        if not file_ids:
            return {}
        placeholders = ",".join("?" for _ in file_ids)
        with self.db.connect() as conn:
            rows = conn.execute(
                f"SELECT id, filename, rel_path FROM files WHERE id IN ({placeholders})",
                tuple(file_ids),
            ).fetchall()
        return {int(r["id"]): {"filename": r["filename"], "rel_path": r["rel_path"]} for r in rows}

    def run_video_queue(self, update: Any, cancel_ev: threading.Event) -> dict[str, Any]:
        log = get_logger()
        results: list[dict[str, Any]] = []
        total_saved = 0
        run_done = 0
        while not cancel_ev.is_set():
            item = self.video_queue.pop_next_pending()
            if not item:
                break
            rem = self.video_queue.pending_count()
            total_count = run_done + 1 + rem
            s = item["settings"]
            cfg_tag = f"{s.get('encoder')} · {s.get('profile')} · .{s.get('container')}"
            update({
                "phase": "encoding_video",
                "done": run_done,
                "total": total_count,
                "item_percent": 0.0,
                "filename": item["filename"],
                "message": f"Encoding video {run_done + 1}/{total_count}: {item['filename']} ({cfg_tag})...",
            })

            def item_progress(patch: dict[str, Any], _done: int = run_done) -> None:
                rem_now = self.video_queue.pending_count()
                merged = dict(patch)
                merged["done"] = _done
                merged["total"] = _done + 1 + rem_now
                update(merged)

            res = encode_single_video(
                item["file_id"],
                self.db,
                self.settings,
                encoder_override=s.get("encoder"),
                profile_override=s.get("profile"),
                container_override=s.get("container"),
                progress_cb=item_progress,
                cancel_event=cancel_ev,
            )
            saved = int(res.get("bytes_saved") or 0)
            total_saved += saved
            status_txt = str(res.get("status", "done"))
            reason_txt = str(res.get("reason", ""))
            q_status = (
                "done"
                if status_txt == "encoded"
                else ("cancelled" if status_txt == "cancelled" else ("error" if status_txt == "error" else "skipped"))
            )
            msg = status_txt + (f" ({reason_txt})" if reason_txt else "")
            self.video_queue.mark_item(item["id"], q_status, msg, bytes_saved=saved, reason=reason_txt)
            log.info(
                "[video-queue] %d/%d id=%d (%s) -> %s %s",
                run_done + 1, run_done + 1 + self.video_queue.pending_count(),
                item["file_id"], cfg_tag, status_txt, reason_txt,
            )
            if status_txt == "cancelled" or cancel_ev.is_set():
                break
            run_done += 1
            rem_after = self.video_queue.pending_count()
            update({
                "done": run_done,
                "total": run_done + rem_after,
                "item_percent": 0.0,
                "bytes_saved": total_saved,
                "message": f"Video {run_done}/{run_done + rem_after}: {msg}",
            })
            results.append(res)
        return {"count": len(results), "bytes_saved": total_saved, "results": results}

    def run_image_queue(self, update: Any, cancel_ev: threading.Event) -> dict[str, Any]:
        log = get_logger()
        results: list[dict[str, Any]] = []
        total_saved = 0
        run_done = 0
        while not cancel_ev.is_set():
            item = self.image_queue.pop_next_pending()
            if not item:
                break
            rem = self.image_queue.pending_count()
            total_count = run_done + 1 + rem
            s = item["settings"]
            cfg_tag = f"{s.get('format')} · {s.get('profile')}"
            update({
                "phase": "compressing_image",
                "done": run_done,
                "total": total_count,
                "item_percent": 0.0,
                "filename": item["filename"],
                "message": f"Compressing image {run_done + 1}/{total_count}: {item['filename']} ({cfg_tag})...",
            })
            res = compress_single_image(
                item["file_id"],
                self.db,
                self.settings,
                format_override=s.get("format"),
                profile_override=s.get("profile"),
            )
            saved = int(res.get("bytes_saved") or 0)
            total_saved += saved
            status_txt = str(res.get("status", "done"))
            reason_txt = str(res.get("reason", ""))
            q_status = (
                "done"
                if status_txt == "encoded"
                else ("cancelled" if status_txt == "cancelled" else ("error" if status_txt == "error" else "skipped"))
            )
            msg = status_txt + (f" ({reason_txt})" if reason_txt else "")
            self.image_queue.mark_item(item["id"], q_status, msg, bytes_saved=saved, reason=reason_txt)
            log.info(
                "[image-queue] %d/%d id=%d (%s) -> %s %s",
                run_done + 1, run_done + 1 + self.image_queue.pending_count(),
                item["file_id"], cfg_tag, status_txt, reason_txt,
            )
            run_done += 1
            rem_after = self.image_queue.pending_count()
            update({
                "done": run_done,
                "total": run_done + rem_after,
                "item_percent": 0.0,
                "bytes_saved": total_saved,
                "message": f"Image {run_done}/{run_done + rem_after}: {msg}",
            })
            results.append(res)
        return {"count": len(results), "bytes_saved": total_saved, "results": results}

    def start_video_queue(self) -> bool:
        if self.video_queue.pending_count() == 0:
            return False
        self.queue.set_shutdown_result(False, "")
        return self.jobs.start("encode_videos", self.run_video_queue)

    def start_image_queue(self) -> bool:
        if self.image_queue.pending_count() == 0:
            return False
        self.queue.set_shutdown_result(False, "")
        return self.jobs.start("compress_images", self.run_image_queue)


def _win_shell_reveal(target_str: str) -> bool:
    """Open parent folder in Windows File Explorer and select target_str via SHOpenFolderAndSelectItems."""
    import ctypes
    from ctypes import wintypes

    coinit_apartment = 0x2
    rpc_e_changed_mode = 0x80010106
    s_ok = 0
    s_false = 1

    try:
        ole32 = ctypes.windll.ole32  # type: ignore[attr-defined]
        shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return False

    ole32.CoInitializeEx.argtypes = [wintypes.LPVOID, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None

    shell32.ILCreateFromPathW.argtypes = [wintypes.LPCWSTR]
    shell32.ILCreateFromPathW.restype = ctypes.c_void_p
    shell32.SHOpenFolderAndSelectItems.argtypes = [
        ctypes.c_void_p,
        wintypes.UINT,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long
    shell32.ILFree.argtypes = [ctypes.c_void_p]
    shell32.ILFree.restype = None

    co_hr = ole32.CoInitializeEx(None, coinit_apartment)
    should_uninit = co_hr in (s_ok, s_false)
    if co_hr < 0 and (co_hr & 0xFFFFFFFF) != rpc_e_changed_mode:
        return False

    pidl = None
    try:
        pidl = shell32.ILCreateFromPathW(target_str)
        if not pidl:
            return False
        hr = shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
        return hr >= 0
    except OSError:
        return False
    finally:
        if pidl:
            shell32.ILFree(pidl)
        if should_uninit:
            ole32.CoUninitialize()


def reveal_in_file_manager(target_path: Path) -> None:
    """Open the containing folder and select/highlight target_path in the OS file manager."""
    target_str = os.path.normpath(os.path.abspath(str(target_path)))
    if os.name == "nt":
        if target_str.startswith("\\\\?\\") and not target_str.startswith("\\\\?\\UNC\\") and len(target_str) < 260:
            target_str = target_str[4:]
        if not _win_shell_reveal(target_str):
            subprocess.Popen(f'explorer.exe /select,"{target_str}"')
        return

    if sys.platform == "darwin":
        subprocess.Popen(["open", "-R", target_str])
        return

    subprocess.Popen(["xdg-open", str(Path(target_str).parent)])


def make_handler(ctx: AppContext) -> type[BaseHTTPRequestHandler]:
    class CleanerHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Keep console clean during UI use
            return

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def _serve_file(self, file_path: Path, content_type: str | None = None, cache_sec: int = 0) -> None:
            if not file_path.exists() or not file_path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            data = file_path.read_bytes()
            ctype = content_type or mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", f"public, max-age={cache_sec}" if cache_sec > 0 else "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            def q_str(k: str, default: str = "") -> str:
                vals = qs.get(k)
                return vals[0] if vals else default

            def q_int(k: str, default: int) -> int:
                try:
                    return int(q_str(k, str(default)))
                except ValueError:
                    return default

            if path == "/":
                self._serve_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
                return
            if path.startswith("/static/"):
                rel = path[len("/static/"):]
                safe_p = (STATIC_DIR / rel).resolve()
                if STATIC_DIR.resolve() in safe_p.parents:
                    self._serve_file(safe_p)
                else:
                    self.send_error(HTTPStatus.FORBIDDEN)
                return

            if path.startswith("/api/thumb/"):
                try:
                    fid = int(path.rsplit("/", 1)[-1])
                except ValueError:
                    self.send_error(HTTPStatus.BAD_REQUEST)
                    return
                with ctx.db.connect() as conn:
                    row = conn.execute(
                        """
                        SELECT f.id, f.mtime_ns, f.rel_path, f.category, v.root_path
                        FROM files f JOIN volumes v ON v.volume_id = f.volume_id
                        WHERE f.id = ?
                        """,
                        (fid,),
                    ).fetchone()
                if not row:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                src_p = Path(row["root_path"]) / row["rel_path"]
                thumb = get_or_create_thumb(row["id"], row["mtime_ns"], src_p, row["category"])
                if not thumb:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                self._serve_file(thumb, "image/webp", cache_sec=86400)
                return

            if path == "/api/drives":
                self._send_json(list_mounted_drives())
                return

            if path == "/api/diagnostics":
                self._send_json(collect_disk_diagnostics())
                return

            if path == "/api/settings":
                self._send_json(ctx.settings.to_dict())
                return

            if path == "/api/jobs/status":
                snap = ctx.jobs.snapshot()
                q_snap = ctx.queue.snapshot()
                vq_snap = ctx.video_queue.snapshot()
                iq_snap = ctx.image_queue.snapshot()
                snap["shutdown_after"] = q_snap["shutdown_after"]
                snap["shutdown_scheduled"] = q_snap["shutdown_scheduled"]
                snap["shutdown_message"] = q_snap["shutdown_message"]
                snap["queue_pending"] = q_snap["pending_count"]
                snap["video_queue_pending"] = vq_snap["pending_count"]
                snap["video_queue_total"] = vq_snap["total_count"]
                snap["image_queue_pending"] = iq_snap["pending_count"]
                snap["image_queue_total"] = iq_snap["total_count"]
                self._send_json(snap)
                return

            if path == "/api/queue":
                snap = ctx.queue.snapshot()
                snap["job_running"] = ctx.jobs.snapshot()["running"]
                self._send_json(snap)
                return

            if path == "/api/videos/queue":
                job_snap = ctx.jobs.snapshot()
                snap = ctx.video_queue.snapshot()
                snap["job_running"] = job_snap["running"]
                snap["active_job_type"] = job_snap["job_type"]
                self._send_json(snap)
                return

            if path == "/api/images/queue":
                job_snap = ctx.jobs.snapshot()
                snap = ctx.image_queue.snapshot()
                snap["job_running"] = job_snap["running"]
                snap["active_job_type"] = job_snap["job_type"]
                self._send_json(snap)
                return

            if path == "/api/overview":
                vol_id = q_str("volume_id") or None
                volumes = ctx.db.list_volumes()
                with ctx.db.connect() as conn:
                    where = "WHERE volume_id = ?" if vol_id else ""
                    params = (vol_id,) if vol_id else ()
                    cat_rows = conn.execute(
                        f"""
                        SELECT category, COUNT(*) AS cnt, COALESCE(SUM(size), 0) AS total_bytes
                        FROM files {where}
                        GROUP BY category
                        ORDER BY total_bytes DESC
                        """,
                        params,
                    ).fetchall()
                    top_folders = conn.execute(
                        f"""
                        SELECT parent_rel, COUNT(*) AS cnt, COALESCE(SUM(size), 0) AS total_bytes
                        FROM files {where}
                        GROUP BY parent_rel
                        ORDER BY total_bytes DESC
                        LIMIT 20
                        """,
                        params,
                    ).fetchall()
                    saved_row = conn.execute(
                        "SELECT COALESCE(SUM(bytes_saved), 0) AS saved FROM actions_log WHERE status != 'restored'"
                    ).fetchone()
                    recent_actions = conn.execute(
                        "SELECT * FROM actions_log ORDER BY created_at DESC, id DESC LIMIT 15"
                    ).fetchall()

                vol_map = {v["volume_id"]: v for v in volumes}
                quarantine_bytes = 0
                for v in volumes:
                    if v["is_online"] and v["root_path"]:
                        quarantine_bytes += get_quarantine_usage_bytes(Path(v["root_path"]) / QUARANTINE_DIR_NAME)

                enriched_recent = []
                for r in recent_actions:
                    item = dict(r)
                    item.update(classify_action_state(item, vol_map))
                    enriched_recent.append(item)

                self._send_json({
                    "volumes": volumes,
                    "categories": [dict(r) for r in cat_rows],
                    "top_folders": [dict(r) for r in top_folders],
                    "total_saved_bytes": int(saved_row["saved"]) if saved_row else 0,
                    "quarantine_bytes": quarantine_bytes,
                    "recent_actions": enriched_recent,
                })
                return

            if path == "/api/duplicates":
                vol_id = q_str("volume_id") or None
                cross = q_str("cross_drive", "1") == "1"
                hide_sys_raw = q_str("hide_sys", "")
                hide_sys = None if hide_sys_raw == "" else (hide_sys_raw == "1")
                res = query_duplicate_groups(
                    ctx.db, ctx.settings, volume_id=vol_id, cross_drive=cross,
                    hide_system_libs=hide_sys,
                    limit=q_int("limit", 40), offset=q_int("offset", 0),
                )
                self._send_json(res)
                return

            if path == "/api/similar":
                vol_id = q_str("volume_id") or None
                hide_sys_raw = q_str("hide_sys", "")
                hide_sys = None if hide_sys_raw == "" else (hide_sys_raw == "1")
                res = find_similar_version_groups(
                    ctx.db, volume_id=vol_id,
                    settings=ctx.settings,
                    hide_system_libs=hide_sys,
                    limit=q_int("limit", 40), offset=q_int("offset", 0),
                )
                self._send_json(res)
                return

            if path == "/api/trash":
                vol_id = q_str("volume_id") or None
                res = query_trash_candidates(
                    ctx.db, volume_id=vol_id,
                    min_score=q_int("min_score", 40),
                    settings=ctx.settings,
                    limit=q_int("limit", 50), offset=q_int("offset", 0),
                )
                self._send_json(res)
                return

            if path == "/api/videos":
                vol_id = q_str("volume_id") or None
                status_filter = q_str("status", "candidate")
                res = query_video_candidates(
                    ctx.db, volume_id=vol_id, status_filter=status_filter,
                    limit=q_int("limit", 50), offset=q_int("offset", 0),
                )
                self._send_json(res)
                return

            if path == "/api/images":
                vol_id = q_str("volume_id") or None
                status_filter = q_str("status", "candidate")
                res = query_image_candidates(
                    ctx.db, volume_id=vol_id, status_filter=status_filter,
                    limit=q_int("limit", 50), offset=q_int("offset", 0),
                )
                self._send_json(res)
                return

            if path == "/api/quarantine":
                q_items: list[dict[str, Any]] = []
                for v in ctx.db.list_volumes():
                    if not v["is_online"] or not v["root_path"]:
                        continue
                    q_root = Path(v["root_path"]) / QUARANTINE_DIR_NAME
                    if not q_root.exists():
                        continue
                    for root, _, files in os.walk(q_root):
                        for name in files:
                            fp = Path(root) / name
                            try:
                                st = fp.stat()
                                rel = str(fp.relative_to(q_root))
                                q_items.append({
                                    "volume_id": v["volume_id"],
                                    "volume_label": v["label"],
                                    "q_path": str(fp),
                                    "rel_path": rel,
                                    "restore_target": str(Path(v["root_path"]) / rel),
                                    "size": st.st_size,
                                    "mtime": st.st_mtime,
                                })
                            except OSError:
                                pass
                q_items.sort(key=lambda x: x["mtime"], reverse=True)
                self._send_json({"items": q_items[:200], "total_items": len(q_items), "total_bytes": sum(i["size"] for i in q_items)})
                return

            if path == "/api/history":
                vol_id = q_str("volume_id") or None
                res = ctx.db.query_actions(
                    volume_id=vol_id,
                    action_filter=q_str("action_type", ""),
                    status_filter=q_str("status", ""),
                    search=q_str("q", ""),
                    limit=q_int("limit", 40),
                    offset=q_int("offset", 0),
                )
                vol_map = {v["volume_id"]: v for v in ctx.db.list_volumes()}
                for it in res["items"]:
                    it.update(classify_action_state(it, vol_map))
                self._send_json(res)
                return

            if path == "/api/history/export":
                vol_id = q_str("volume_id") or None
                fmt = q_str("format", "csv").lower()
                res = ctx.db.query_actions(
                    volume_id=vol_id,
                    action_filter=q_str("action_type", ""),
                    status_filter=q_str("status", ""),
                    search=q_str("q", ""),
                    limit=100_000,
                    offset=0,
                )
                if fmt == "json":
                    body = json.dumps(res["items"], indent=2).encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Disposition", 'attachment; filename="smart_cleaner_history.json"')
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                buf = io.StringIO()
                writer = csv.writer(buf)
                writer.writerow([
                    "id", "created_at_iso", "action_type", "status", "volume_id",
                    "volume_label", "source_path", "dest_path",
                    "bytes_before", "bytes_after", "bytes_saved", "restored_at", "purged_at", "details",
                ])
                for it in res["items"]:
                    iso = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(it["created_at"])) if it["created_at"] else ""
                    writer.writerow([
                        it["id"], iso, it["action_type"], it["status"], it["volume_id"],
                        it.get("volume_label") or "", it["source_path"], it["dest_path"],
                        it["bytes_before"], it["bytes_after"], it["bytes_saved"],
                        it.get("restored_at") or "", it.get("purged_at") or "", it["details"],
                    ])
                body = buf.getvalue().encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="smart_cleaner_history.csv"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            data = self._read_json()

            if path == "/api/settings":
                for k, v in data.items():
                    if hasattr(ctx.settings, k):
                        setattr(ctx.settings, k, v)
                ctx.settings.save()
                setup_logging(ctx.settings.debug_logs)
                get_logger().info("[settings] Updated: multithread=%s threads=%s parallel_disks=%s min_dup=%s",
                                  ctx.settings.multithread_hashing, ctx.settings.hash_threads,
                                  ctx.settings.parallel_physical_disks, ctx.settings.min_duplicate_bytes)
                self._send_json({"ok": True, "settings": ctx.settings.to_dict()})
                return

            if path == "/api/whitelist/add":
                added = 0
                h = str(data.get("full_hash") or "").strip()
                if h and h not in ctx.settings.whitelisted_hashes:
                    ctx.settings.whitelisted_hashes.append(h)
                    added += 1
                for extra_h in data.get("hashes") or []:
                    hs = str(extra_h or "").strip()
                    if hs and hs not in ctx.settings.whitelisted_hashes:
                        ctx.settings.whitelisted_hashes.append(hs)
                        added += 1
                sk = str(data.get("similar_key") or "").strip()
                if sk and sk not in ctx.settings.whitelisted_similar_keys:
                    ctx.settings.whitelisted_similar_keys.append(sk)
                    added += 1
                fp = str(data.get("folder_path") or "").strip()
                if fp and fp not in ctx.settings.whitelisted_paths:
                    ctx.settings.whitelisted_paths.append(fp)
                    added += 1
                ctx.settings.save()
                get_logger().info("[whitelist] Added %d rule(s) (hashes=%d, folders=%d, similar=%d)",
                                  added, len(ctx.settings.whitelisted_hashes),
                                  len(ctx.settings.whitelisted_paths), len(ctx.settings.whitelisted_similar_keys))
                self._send_json({"ok": True, "added": added, "settings": ctx.settings.to_dict()})
                return

            if path == "/api/whitelist/remove":
                if data.get("clear_all"):
                    ctx.settings.whitelisted_hashes = []
                    ctx.settings.whitelisted_similar_keys = []
                    ctx.settings.whitelisted_paths = []
                else:
                    h = str(data.get("full_hash") or "").strip()
                    if h:
                        ctx.settings.whitelisted_hashes = [x for x in ctx.settings.whitelisted_hashes if x != h]
                    sk = str(data.get("similar_key") or "").strip()
                    if sk:
                        ctx.settings.whitelisted_similar_keys = [x for x in ctx.settings.whitelisted_similar_keys if x != sk]
                    fp = str(data.get("folder_path") or "").strip()
                    if fp:
                        ctx.settings.whitelisted_paths = [x for x in ctx.settings.whitelisted_paths if x != fp]
                ctx.settings.save()
                self._send_json({"ok": True, "settings": ctx.settings.to_dict()})
                return

            if path == "/api/jobs/cancel":
                ctx.jobs.cancel()
                ctx.queue.cancel_pending()
                ctx.video_queue.cancel_pending()
                ctx.image_queue.cancel_pending()
                self._send_json({"ok": True})
                return

            if path == "/api/jobs/shutdown-after":
                enabled = bool(data.get("enabled", False))
                ctx.queue.set_shutdown_after(enabled)
                self._send_json({"ok": True, "shutdown_after": enabled})
                return

            if path == "/api/power/abort-shutdown":
                ok, msg = abort_windows_shutdown(dry_run=ctx.dry_run_power)
                ctx.queue.set_shutdown_result(False, msg if ok else "")
                ctx.queue.set_shutdown_after(False)
                self._send_json({"ok": ok, "message": msg})
                return

            if path == "/api/queue/add":
                paths = data.get("paths") or ([] if not data.get("path") else [data.get("path")])
                added, rejected = ctx.queue.add_paths([str(p) for p in paths])
                self._send_json({"added": added, "rejected": rejected, "queue": ctx.queue.snapshot()})
                return

            if path == "/api/queue/remove":
                removed = ctx.queue.remove(str(data.get("id") or ""))
                self._send_json({"removed": removed, "queue": ctx.queue.snapshot()})
                return

            if path == "/api/queue/clear":
                ctx.queue.clear_non_running()
                self._send_json({"queue": ctx.queue.snapshot()})
                return

            if path == "/api/queue/start":
                cross_drive = bool(data.get("cross_drive", True))
                probe_media = bool(data.get("probe_media", True))
                parallel_disks = bool(data.get("parallel_physical_disks", ctx.settings.parallel_physical_disks))
                if "shutdown_after" in data:
                    ctx.queue.set_shutdown_after(bool(data["shutdown_after"]))
                ctx.queue.set_shutdown_result(False, "")
                if not ctx.queue.snapshot()["pending_count"]:
                    self._send_json({"error": "Scan queue is empty"}, status=400)
                    return

                ctx.queue.arm(cross_drive=cross_drive, probe_media=probe_media, parallel_disks=parallel_disks)
                started = ctx.start_scan_queue()
                snap = ctx.queue.snapshot()
                snap["job_running"] = ctx.jobs.snapshot()["running"]
                self._send_json({"ok": True, "started": started, "queued": True, "queue": snap})
                return

            if path == "/api/jobs/scan":
                target = str(data.get("target_path") or "").strip()
                if not target or not Path(target).exists():
                    self._send_json({"error": "Valid folder or drive path is required"}, status=400)
                    return
                cross_drive = bool(data.get("cross_drive", True))
                probe_media = bool(data.get("probe_media", True))
                if "shutdown_after" in data:
                    ctx.queue.set_shutdown_after(bool(data["shutdown_after"]))
                ctx.queue.set_shutdown_result(False, "")

                def run_full_scan(update: Any, cancel_ev: threading.Event) -> dict[str, Any]:
                    return run_full_scan_pipeline(
                        target, ctx.db, ctx.settings,
                        cross_drive=cross_drive, probe_media=probe_media,
                        progress_cb=update, cancel_event=cancel_ev,
                    )

                started = ctx.jobs.start("scan", run_full_scan)
                if started:
                    self._send_json({"ok": True, "started": True, "queued": False, "queue": ctx.queue.snapshot()})
                    return

                added, _ = ctx.queue.add_paths(
                    [target],
                    cross_drive=cross_drive,
                    probe_media=probe_media,
                    auto_start=True,
                )
                started_q = ctx.start_scan_queue()
                snap = ctx.queue.snapshot()
                snap["job_running"] = ctx.jobs.snapshot()["running"]
                self._send_json({
                    "ok": True,
                    "started": started_q,
                    "queued": True,
                    "added": added,
                    "queue": snap,
                })
                return

            if path in ("/api/files/open", "/api/files/reveal"):
                fid = int(data.get("file_id") or 0)
                with ctx.db.connect() as conn:
                    row = conn.execute(
                        "SELECT f.rel_path, f.volume_id, v.root_path FROM files f JOIN volumes v ON v.volume_id = f.volume_id WHERE f.id = ?",
                        (fid,),
                    ).fetchone()
                if not row:
                    self._send_json({"error": "File not found in catalog"}, status=404)
                    return
                fp = Path(row["root_path"]) / row["rel_path"]
                if not fp.exists():
                    self._send_json({"error": f"File not found on disk: {fp}"}, status=404)
                    return
                if path == "/api/files/open":
                    if os.name == "nt":
                        os.startfile(str(fp))  # type: ignore[attr-defined]
                else:
                    reveal_in_file_manager(fp)
                self._send_json({"ok": True, "path": str(fp)})
                return

            if path == "/api/files/cleanup":
                ids = [int(i) for i in data.get("file_ids", [])]
                mode = str(data.get("mode") or "quarantine")  # quarantine | delete | hardlink
                keeper_map = {str(k): int(v) for k, v in (data.get("keeper_map") or {}).items()}
                freed = 0
                processed = 0
                errors: list[str] = []

                vol_map = {v["volume_id"]: v for v in ctx.db.list_volumes()}
                with ctx.db.connect() as conn:
                    file_rows = {}
                    for fid in ids:
                        r = conn.execute("SELECT * FROM files WHERE id = ?", (fid,)).fetchone()
                        if r:
                            file_rows[fid] = dict(r)
                    keeper_rows = {}
                    for kid in set(keeper_map.values()):
                        kr = conn.execute("SELECT * FROM files WHERE id = ?", (kid,)).fetchone()
                        if kr:
                            keeper_rows[kid] = dict(kr)

                for fid in ids:
                    row = file_rows.get(fid)
                    if not row:
                        continue
                    v = vol_map.get(row["volume_id"])
                    if not v or not v["is_online"]:
                        errors.append(f"Offline drive for {row['filename']}")
                        continue
                    fp = Path(v["root_path"]) / row["rel_path"]
                    if not fp.exists():
                        ctx.db.delete_file_record(fid)
                        continue
                    try:
                        sz = fp.stat().st_size
                        base_details = {
                            "file_id": fid,
                            "rel_path": row["rel_path"],
                            "category": row["category"],
                            "partial_hash": row["partial_hash"],
                            "full_hash": row["full_hash"],
                            "orig_media_meta": row["media_meta"] or "{}",
                            "trash_score": row["trash_score"],
                        }
                        if mode == "hardlink" and str(fid) in keeper_map:
                            k_row = keeper_rows.get(keeper_map[str(fid)])
                            if k_row and k_row["volume_id"] == row["volume_id"]:
                                k_path = Path(v["root_path"]) / k_row["rel_path"]
                                hl_details = dict(base_details)
                                hl_details["keeper_file_id"] = k_row["id"]
                                hl_details["keeper_rel_path"] = k_row["rel_path"]
                                replace_with_hardlink(fp, k_path, row["volume_id"], ctx.db, extra_details=hl_details)
                                ctx.db.delete_file_record(fid)
                                freed += sz
                                processed += 1
                                continue
                        if mode == "delete":
                            prev_mode = ctx.settings.safety_mode
                            ctx.settings.safety_mode = "strict"
                            try:
                                dispose_original(
                                    fp,
                                    row["volume_id"],
                                    row["rel_path"],
                                    ctx.settings,
                                    ctx.db,
                                    action_type="cleanup_delete",
                                    extra_details=base_details,
                                )
                            finally:
                                ctx.settings.safety_mode = prev_mode
                        else:
                            dispose_original(
                                fp,
                                row["volume_id"],
                                row["rel_path"],
                                ctx.settings,
                                ctx.db,
                                action_type="cleanup_quarantine",
                                extra_details=base_details,
                            )
                        ctx.db.delete_file_record(fid)
                        freed += sz
                        processed += 1
                    except Exception as exc:
                        errors.append(f"{row['filename']}: {exc}")

                self._send_json({"processed": processed, "freed_bytes": freed, "errors": errors})
                return

            def _media_queue_snap(queue_mgr: EncodeQueueManager) -> dict[str, Any]:
                snap = queue_mgr.snapshot()
                job_snap = ctx.jobs.snapshot()
                snap["job_running"] = job_snap["running"]
                snap["active_job_type"] = job_snap["job_type"]
                return snap

            def enqueue_media_requests(
                queue_mgr: EncodeQueueManager,
                starter_fn: Any,
                empty_err: str,
                settings_builder: Any,
            ) -> None:
                batches = data.get("requests") if isinstance(data.get("requests"), list) else [data]
                parsed_entries: list[dict[str, Any]] = []
                all_ids: list[int] = []
                for b in batches:
                    if not isinstance(b, dict):
                        continue
                    b_ids = [int(i) for i in (b.get("file_ids") or []) if int(i) > 0]
                    if not b_ids:
                        continue
                    b_settings = settings_builder(b)
                    for fid in b_ids:
                        all_ids.append(fid)
                        parsed_entries.append({"file_id": fid, "settings": b_settings})

                if not parsed_entries:
                    self._send_json({"error": empty_err}, status=400)
                    return

                labels = ctx.lookup_file_labels(all_ids)
                for entry in parsed_entries:
                    meta = labels.get(entry["file_id"], {})
                    entry["filename"] = meta.get("filename") or f"file#{entry['file_id']}"
                    entry["rel_path"] = meta.get("rel_path") or ""

                if "shutdown_after" in data:
                    ctx.queue.set_shutdown_after(bool(data["shutdown_after"]))

                added, skipped = queue_mgr.add_items(parsed_entries)
                started = starter_fn()
                self._send_json({
                    "ok": True,
                    "started": started,
                    "queued": True,
                    "added": added,
                    "added_count": len(added),
                    "skipped_count": skipped,
                    "queue": _media_queue_snap(queue_mgr),
                })

            if path == "/api/videos/encode":
                enqueue_media_requests(
                    ctx.video_queue,
                    ctx.start_video_queue,
                    "No video IDs selected",
                    lambda b: {
                        "encoder": str(b.get("encoder") or ctx.settings.video_encoder),
                        "profile": str(b.get("profile") or ctx.settings.video_profile),
                        "container": str(b.get("container") or ctx.settings.video_container).lower().lstrip("."),
                    },
                )
                return

            if path == "/api/videos/queue/remove":
                removed = ctx.video_queue.remove(str(data.get("id") or ""))
                self._send_json({"removed": removed, "queue": _media_queue_snap(ctx.video_queue)})
                return

            if path == "/api/videos/queue/clear":
                ctx.video_queue.clear_non_running()
                self._send_json({"queue": _media_queue_snap(ctx.video_queue)})
                return

            if path == "/api/images/compress":
                enqueue_media_requests(
                    ctx.image_queue,
                    ctx.start_image_queue,
                    "No image IDs selected",
                    lambda b: {
                        "format": str(b.get("format") or "auto"),
                        "profile": str(b.get("profile") or ctx.settings.image_profile),
                    },
                )
                return

            if path == "/api/images/queue/remove":
                removed = ctx.image_queue.remove(str(data.get("id") or ""))
                self._send_json({"removed": removed, "queue": _media_queue_snap(ctx.image_queue)})
                return

            if path == "/api/images/queue/clear":
                ctx.image_queue.clear_non_running()
                self._send_json({"queue": _media_queue_snap(ctx.image_queue)})
                return

            if path == "/api/quarantine/restore":
                items = data.get("items", [])
                conflict_mode = str(data.get("conflict_mode") or "error")
                restored = 0
                errors: list[str] = []
                for it in items:
                    qp = Path(it.get("q_path", ""))
                    rp = Path(it.get("restore_target", ""))
                    res = restore_quarantine_item(qp, rp, ctx.db, ctx.settings, conflict_mode=conflict_mode)
                    if res.get("ok"):
                        restored += 1
                    elif res.get("error"):
                        errors.append(str(res["error"]))
                self._send_json({"restored": restored, "errors": errors})
                return

            if path == "/api/quarantine/flush":
                freed = 0
                for v in ctx.db.list_volumes():
                    if v["is_online"] and v["root_path"]:
                        q_root = Path(v["root_path"]) / QUARANTINE_DIR_NAME
                        if q_root.exists():
                            usage = get_quarantine_usage_bytes(q_root)
                            freed += purge_oldest_quarantine(
                                q_root,
                                usage + 1,
                                db=ctx.db,
                                volume_id=v["volume_id"],
                                action_type="quarantine_flush",
                            )
                self._send_json({"freed_bytes": freed})
                return

            if path == "/api/history/restore":
                raw_ids = data.get("action_ids")
                if raw_ids is None and data.get("action_id") is not None:
                    raw_ids = [data.get("action_id")]
                action_ids = [int(i) for i in (raw_ids or [])]
                remove_encoded = bool(data.get("remove_encoded", True))
                conflict_mode = str(data.get("conflict_mode") or "error")
                results: list[dict[str, Any]] = []
                errors: list[str] = []
                restored = 0
                for aid in action_ids:
                    res = restore_action(
                        aid,
                        ctx.db,
                        ctx.settings,
                        remove_encoded=remove_encoded,
                        conflict_mode=conflict_mode,
                    )
                    results.append(res)
                    if res.get("ok"):
                        restored += 1
                    else:
                        errors.append(str(res.get("error") or f"Action {aid} failed"))
                self._send_json({"restored": restored, "results": results, "errors": errors})
                return

            self.send_error(HTTPStatus.NOT_FOUND)

    return CleanerHandler


class ExclusiveThreadingHTTPServer(ThreadingHTTPServer):
    """Windows-safe HTTP server that forbids SO_REUSEADDR port hijacking."""

    allow_reuse_address = False


def start_ui_server(
    host: str = "127.0.0.1",
    port: int = DEFAULT_UI_PORT,
    db_path: Path = DEFAULT_DB_PATH,
    dry_run_power: bool = False,
) -> ThreadingHTTPServer:
    ctx = AppContext(db_path=db_path, dry_run_power=dry_run_power)
    if port == 0:
        return ExclusiveThreadingHTTPServer((host, 0), make_handler(ctx))

    last_err: OSError | None = None
    for candidate in range(port, port + 50):
        try:
            server = ExclusiveThreadingHTTPServer((host, candidate), make_handler(ctx))
            return server
        except OSError as exc:
            last_err = exc
    raise OSError(f"Failed to bind UI server on ports {port}-{port + 49}: {last_err}")
