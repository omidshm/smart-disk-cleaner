"""End-to-end sandbox verification suite for Smart Disk Cleaner."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from PIL import Image, ImageDraw
from config import QUARANTINE_DIR_NAME, CleanerSettings
from core.catalog import CatalogDB, VolumeInfo
from core.duplicates import query_duplicate_groups, run_duplicate_hashing
from core.image_analyzer import analyze_images_in_catalog, query_image_candidates
from core.image_encoder import compress_single_image
from core.safety import replace_with_hardlink
from core.scanner import scan_directory
from core.similarity import find_similar_version_groups
from core.trash_ranker import query_trash_candidates, refresh_trash_scores
from core.video_analyzer import analyze_videos_in_catalog, query_video_candidates
from core.video_encoder import encode_single_video
from ui.server import start_ui_server


def _make_textured_image(path: Path, size: tuple[int, int] = (1400, 1000), fmt: str = "BMP", exif: bytes | None = None) -> None:
    """Create a realistic photo-like textured image that produces bloated PNG/Q98-JPEG sizes."""
    w, h = size
    # Deterministic smooth + fine detail texture so PNG/Q98-JPEG stay large while lossy/modern codecs compress well
    noise = Image.effect_noise((w, h), 28).convert("RGB")
    base = Image.new("RGB", (w, h))
    draw = ImageDraw.Draw(base)
    for y in range(0, h, 8):
        c = (int(40 + (y / h) * 180), int(110 + (y % 90)), 170)
        draw.rectangle([0, y, w, y + 8], fill=c)
    for i in range(0, w, 60):
        draw.ellipse([i, (i * 3) % (h - 120), i + 90, ((i * 3) % (h - 120)) + 90], fill=(230, 140, 60))
    img = Image.blend(base, noise, alpha=0.25)
    kwargs = {}
    if fmt == "JPEG":
        kwargs["quality"] = 98
        kwargs["subsampling"] = 0
    if exif:
        kwargs["exif"] = exif
    img.save(path, format=fmt, **kwargs)


def _make_test_video(path: Path, codec: str = "mjpeg", duration: int = 4, extra: list[str] | None = None) -> None:
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"testsrc2=size=1280x720:rate=30:duration={duration}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
        "-c:v", codec,
    ]
    if extra:
        cmd.extend(extra)
    cmd.extend(["-c:a", "aac", "-b:a", "128k", str(path)])
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"Failed generating sample video {codec}: {proc.stderr}")


class SmartDiskCleanerSandboxTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sdc_sandbox_"))
        self.disk_a = self.tmp / "DiskA"
        self.disk_b = self.tmp / "DiskB"
        self.staging = self.tmp / "Staging"
        self.disk_a.mkdir()
        self.disk_b.mkdir()
        self.staging.mkdir()

        self.db_path = self.tmp / "catalog.db"
        self.db = CatalogDB(self.db_path)
        self.settings = CleanerSettings(
            protected_paths=[str(self.disk_a / "Family")],
            priority_keep_paths=[str(self.disk_a / "Archive")],
            staging_dir=str(self.staging),
            safety_mode="rolling",
            quarantine_buffer_gb=1.0,
            min_duplicate_bytes=100,
            video_encoder="av1_nvenc",
            video_profile="near_original",
            video_container="mp4",
            video_min_savings_pct=15.0,
            image_photo_format="heic",
            image_graphic_format="webp",
            image_min_savings_pct=15.0,
            image_min_saved_bytes=10_000,
        )
        self.vol_a = VolumeInfo("VIRT-AAAA1111", "Movies_HDD", "X:", "NTFS", 4_000_000_000, 20_000_000, str(self.disk_a))
        self.vol_b = VolumeInfo("VIRT-BBBB2222", "Backup_HDD", "Y:", "NTFS", 4_000_000_000, 500_000_000, str(self.disk_b))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_end_to_end_pipeline(self) -> None:
        # 1. Exact duplicates + same-size non-duplicates + cross-drive matches
        (self.disk_a / "Archive").mkdir()
        (self.disk_a / "Downloads").mkdir()
        (self.disk_a / "Family").mkdir()
        (self.disk_b / "Backups").mkdir()

        payload = b"SMART-CLEANER-PAYLOAD-" * 500
        (self.disk_a / "Archive" / "report.bin").write_bytes(payload)
        (self.disk_a / "Downloads" / "report (1).bin").write_bytes(payload)
        (self.disk_b / "Backups" / "report.bin").write_bytes(payload)

        # Same size, different middle bytes
        diff_a = b"A" * 5000 + b"1" * 1000 + b"Z" * 5000
        diff_b = b"A" * 5000 + b"2" * 1000 + b"Z" * 5000
        (self.disk_a / "Archive" / "same_size_a.dat").write_bytes(diff_a)
        (self.disk_a / "Archive" / "same_size_b.dat").write_bytes(diff_b)

        # 2. Versioned APKs & platform variants
        (self.disk_a / "Downloads" / "app_example_v1.0.0.apk").write_bytes(b"apk100" * 15000)
        (self.disk_a / "Downloads" / "app_example_v1.1.0.apk").write_bytes(b"apk110" * 16000)
        (self.disk_a / "Downloads" / "app_example_v1.10.0.apk").write_bytes(b"apk1100" * 17000)
        (self.disk_a / "Downloads" / "tool_x64.exe").write_bytes(b"x64" * 30000)
        (self.disk_a / "Downloads" / "tool_arm64.exe").write_bytes(b"arm64" * 30000)

        # 3. Trash candidates (old setup, extracted archive + folder, junk, vs protected camera photo)
        old_setup = self.disk_a / "Downloads" / "browser_setup_v1.exe"
        old_setup.write_bytes(b"setup" * 25000)
        old_ts = time.time() - (4 * 365 * 86400)
        os.utime(old_setup, (old_ts, old_ts))

        (self.disk_a / "Downloads" / "myproj.zip").write_bytes(b"zip" * 30000)
        (self.disk_a / "Downloads" / "myproj").mkdir()
        (self.disk_a / "Downloads" / "Thumbs.db").write_bytes(b"thumbs")

        # 4. Bloated images (BMP + high-BPP JPEG + PNG)
        exif = Image.Exif()
        exif[0x010F] = "PixelTestCam"
        exif_bytes = exif.tobytes()

        bmp_path = self.disk_a / "Downloads" / "uncompressed_photo.bmp"
        jpg_path = self.disk_a / "Family" / "IMG_20250101.jpg"  # Note: Family is in protected_paths for scanner!
        # Put bloated camera jpg in Camera folder so scanner picks it up
        (self.disk_a / "Camera").mkdir()
        cam_jpg = self.disk_a / "Camera" / "IMG_20250101.jpg"
        png_path = self.disk_a / "Downloads" / "screenshot_big.png"

        _make_textured_image(bmp_path, (1200, 900), "BMP")
        _make_textured_image(cam_jpg, (1400, 1000), "JPEG", exif=exif_bytes)
        _make_textured_image(png_path, (1200, 900), "PNG")
        orig_cam_mtime = int(cam_jpg.stat().st_mtime_ns)

        # 5. Bloated MJPEG video + already-efficient HEVC video
        bloated_vid = self.disk_a / "Camera" / "VID_bloated.avi"
        optimal_vid = self.disk_a / "Camera" / "VID_optimal.mp4"
        _make_test_video(bloated_vid, codec="mjpeg", duration=3, extra=["-q:v", "2"])
        _make_test_video(optimal_vid, codec="libx265", duration=3, extra=["-crf", "28", "-preset", "fast"])
        orig_vid_mtime = int(bloated_vid.stat().st_mtime_ns)

        # --- SCAN BOTH DISKS ---
        st_a = scan_directory(self.disk_a, self.db, self.settings, volume_override=self.vol_a)
        st_b = scan_directory(self.disk_b, self.db, self.settings, volume_override=self.vol_b)
        self.assertGreaterEqual(st_a.files_scanned, 12)
        self.assertEqual(st_b.files_scanned, 1)
        # Protected Family folder must be skipped
        with self.db.connect() as conn:
            rel_paths = [r["rel_path"] for r in conn.execute("SELECT rel_path FROM files").fetchall()]
        self.assertFalse(any("Family" in p for p in rel_paths))

        # --- DUPLICATES ---
        dh = run_duplicate_hashing(self.db, self.settings, cross_drive=True)
        self.assertGreaterEqual(dh["full_hashed"], 3)
        dupes = query_duplicate_groups(self.db, self.settings, volume_id=self.vol_a.volume_id, cross_drive=True)
        self.assertEqual(dupes["total_groups"], 1)
        grp = dupes["groups"][0]
        self.assertEqual(grp["count"], 3)
        self.assertEqual(grp["items"][0]["recommended_action"], "keep")
        self.assertIn("Archive", grp["items"][0]["rel_path"])

        # Hardlink test between Archive\report.bin and Downloads\report (1).bin
        keeper_p = Path(grp["items"][0]["full_path"])
        dupe_local = next(i for i in grp["items"] if i["volume_id"] == self.vol_a.volume_id and i["recommended_action"] != "keep")
        self.assertTrue(replace_with_hardlink(Path(dupe_local["full_path"]), keeper_p, self.vol_a.volume_id, self.db))
        self.assertEqual(os.stat(keeper_p).st_ino, os.stat(dupe_local["full_path"]).st_ino)

        # --- SIMILAR / VERSION GROUPING ---
        sim = find_similar_version_groups(self.db, volume_id=self.vol_a.volume_id)
        apk_family = next((g for g in sim["groups"] if g["family_name"] == "app example"), None)
        self.assertIsNotNone(apk_family)
        self.assertEqual(apk_family["items"][0]["version_str"], "1.10.0")
        self.assertEqual(apk_family["items"][0]["recommended_action"], "keep_newest")
        # x64 vs arm64 must NOT merge into one family
        tool_families = [g for g in sim["groups"] if g["family_name"] == "tool"]
        self.assertEqual(len(tool_families), 0)

        # --- TRASH RANKING ---
        refresh_trash_scores(self.db, self.settings, volume_id=self.vol_a.volume_id)
        trash = query_trash_candidates(self.db, volume_id=self.vol_a.volume_id, min_score=40)
        flagged_names = {it["filename"] for it in trash["items"]}
        self.assertIn("browser_setup_v1.exe", flagged_names)
        self.assertIn("myproj.zip", flagged_names)
        self.assertIn("Thumbs.db", flagged_names)
        self.assertNotIn("IMG_20250101.jpg", flagged_names)

        # --- IMAGE ANALYZE & COMPRESS (HEIC + WebP + AVIF) ---
        img_stats = analyze_images_in_catalog(self.db, volume_id=self.vol_a.volume_id, min_size_bytes=20_000)
        self.assertGreaterEqual(img_stats["candidates"], 2)
        img_cands = query_image_candidates(self.db, volume_id=self.vol_a.volume_id)
        by_name = {it["filename"]: it for it in img_cands["items"]}
        self.assertIn("uncompressed_photo.bmp", by_name)
        self.assertIn("screenshot_big.png", by_name)

        # Compress BMP -> HEIC
        res_bmp = compress_single_image(by_name["uncompressed_photo.bmp"]["id"], self.db, self.settings, format_override="heic")
        self.assertEqual(res_bmp["status"], "encoded")
        self.assertGreater(res_bmp["saved_pct"], 50.0)
        self.assertTrue(Path(res_bmp["new_path"]).exists())

        # Compress PNG -> WebP
        res_png = compress_single_image(by_name["screenshot_big.png"]["id"], self.db, self.settings, format_override="webp")
        self.assertEqual(res_png["status"], "encoded")
        self.assertTrue(Path(res_png["new_path"]).exists())

        # Compress Camera JPG -> AVIF if candidate (preserving EXIF & mtime)
        if "IMG_20250101.jpg" in by_name:
            res_jpg = compress_single_image(by_name["IMG_20250101.jpg"]["id"], self.db, self.settings, format_override="avif")
            self.assertEqual(res_jpg["status"], "encoded")
            new_cam = Path(res_jpg["new_path"])
            self.assertAlmostEqual(new_cam.stat().st_mtime_ns / 1e9, orig_cam_mtime / 1e9, delta=2.0)
            with Image.open(new_cam) as chk:
                self.assertTrue(chk.info.get("exif"))

        # --- VIDEO ANALYZE & ENCODE (1-by-1 av1_nvenc) ---
        vid_stats = analyze_videos_in_catalog(self.db, volume_id=self.vol_a.volume_id, min_size_bytes=50_000)
        self.assertGreaterEqual(vid_stats["candidates"], 1)
        vid_cands = query_video_candidates(self.db, volume_id=self.vol_a.volume_id, status_filter="candidate")
        vid_names = {it["filename"] for it in vid_cands["items"]}
        self.assertIn("VID_bloated.avi", vid_names)
        self.assertNotIn("VID_optimal.mp4", vid_names)

        bloated_row = next(it for it in vid_cands["items"] if it["filename"] == "VID_bloated.avi")
        res_vid = encode_single_video(bloated_row["id"], self.db, self.settings, encoder_override="av1_nvenc", profile_override="near_original")
        self.assertEqual(res_vid["status"], "encoded")
        self.assertGreater(res_vid["saved_pct"], 25.0)
        new_vid = Path(res_vid["new_path"])
        self.assertEqual(new_vid.name, "VID_bloated.av1_nvenc.mp4")
        self.assertTrue(new_vid.exists())
        self.assertAlmostEqual(new_vid.stat().st_mtime_ns / 1e9, orig_vid_mtime / 1e9, delta=2.0)

        # Verify quarantine folder created on DiskA
        self.assertTrue((self.disk_a / QUARANTINE_DIR_NAME).exists())

        # Simulate DiskB being unplugged (offline) and verify cross-HDD duplicate still reports it as offline
        shutil.rmtree(self.disk_b)
        dupes_offline = query_duplicate_groups(self.db, self.settings, volume_id=self.vol_a.volume_id, cross_drive=True)
        # Archive\report.bin + DiskB\Backups\report.bin still form a cross-drive duplicate group!
        self.assertEqual(dupes_offline["total_groups"], 1)
        offline_items = [it for it in dupes_offline["groups"][0]["items"] if not it["is_online"]]
        self.assertEqual(len(offline_items), 1)
        self.assertEqual(offline_items[0]["volume_label"], "Backup_HDD")

        # --- LOCAL WEB DASHBOARD SMOKE TEST ---
        server = start_ui_server(host="127.0.0.1", port=0, db_path=self.db_path)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            for endpoint in ("/", "/api/overview", "/api/drives", "/api/diagnostics", "/api/settings", "/api/duplicates", "/api/similar", "/api/trash", "/api/videos?status=all", "/api/images?status=all", "/api/quarantine"):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{endpoint}", timeout=15) as resp:
                    self.assertEqual(resp.status, 200, f"Endpoint {endpoint} failed")
                    body = resp.read().decode("utf-8")
                    if endpoint.startswith("/api/"):
                        parsed = json.loads(body)
                        if endpoint == "/api/drives":
                            self.assertIn("physical_groups", parsed)
                            self.assertGreaterEqual(len(parsed["physical_groups"]), 1)
                            first_part = parsed["physical_groups"][0]["partitions"][0]
                            self.assertIn("volume_label", first_part)
                            self.assertIn("media_type", first_part)
                        elif endpoint == "/api/diagnostics":
                            self.assertIn("disks", parsed)
                            self.assertGreaterEqual(parsed["total_disks"], 1)
        finally:
            server.shutdown()
            server.server_close()

    def test_multithread_hash_parallel_queue_and_port_fallback(self) -> None:
        import socket

        # 1. Port fallback test
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        busy_port = blocker.getsockname()[1]
        blocker.listen(1)
        try:
            srv = start_ui_server(host="127.0.0.1", port=busy_port, db_path=self.db_path, dry_run_power=True)
            try:
                self.assertGreater(srv.server_address[1], busy_port)
            finally:
                srv.server_close()
        finally:
            blocker.close()

        # 2. Multi-threaded duplicate hashing test
        mt_dir = self.disk_a / "MT"
        mt_dir.mkdir(exist_ok=True)
        for i in range(6):
            (mt_dir / f"dup_{i}.bin").write_bytes(b"MT-DUP-PAYLOAD-" * 4000)
        self.settings.multithread_hashing = True
        self.settings.hash_threads = 4
        scan_directory(mt_dir, self.db, self.settings, volume_override=self.vol_a)
        dh = run_duplicate_hashing(self.db, self.settings, volume_id=self.vol_a.volume_id, cross_drive=False)
        self.assertEqual(dh["partial_hashed"], 6)
        self.assertEqual(dh["full_hashed"], 6)

        # 3. Parallel queue execution test
        p1 = self.disk_a / "Lane1"
        p2 = self.disk_b / "Lane2"
        p1.mkdir(exist_ok=True)
        p2.mkdir(exist_ok=True)
        (p1 / "f1.txt").write_bytes(b"lane1")
        (p2 / "f2.txt").write_bytes(b"lane2")

        server = start_ui_server(host="127.0.0.1", port=0, db_path=self.db_path, dry_run_power=True)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            req_add = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/queue/add",
                data=json.dumps({"paths": [str(p1), str(p2)]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_add, timeout=5) as r:
                self.assertEqual(len(json.loads(r.read())["added"]), 2)

            req_start = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/queue/start",
                data=json.dumps({"cross_drive": True, "probe_media": False, "parallel_physical_disks": True}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_start, timeout=5) as r:
                self.assertTrue(json.loads(r.read())["started"])

            deadline = time.time() + 15.0
            status = {}
            while time.time() < deadline:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/jobs/status", timeout=5) as r:
                    status = json.loads(r.read())
                if not status["running"]:
                    break
                time.sleep(0.1)

            self.assertFalse(status["running"])
            self.assertEqual(status["phase"], "completed")
            self.assertEqual(status["last_result"]["completed"], 2)
        finally:
            server.shutdown()
            server.server_close()

    def test_http_encode_progress_flow(self) -> None:
        media_dir = self.disk_a / "MediaHTTP"
        media_dir.mkdir(exist_ok=True)
        bmp = media_dir / "big.bmp"
        vid = media_dir / "clip.avi"
        _make_textured_image(bmp, (1000, 800), "BMP")
        _make_test_video(vid, codec="mjpeg", duration=2, extra=["-q:v", "2"])

        scan_directory(media_dir, self.db, self.settings, volume_override=self.vol_a)
        analyze_images_in_catalog(self.db, volume_id=self.vol_a.volume_id, min_size_bytes=10_000)
        analyze_videos_in_catalog(self.db, volume_id=self.vol_a.volume_id, min_size_bytes=10_000)
        img_id = query_image_candidates(self.db, volume_id=self.vol_a.volume_id)["items"][0]["id"]
        vid_id = query_video_candidates(self.db, volume_id=self.vol_a.volume_id)["items"][0]["id"]

        server = start_ui_server(host="127.0.0.1", port=0, db_path=self.db_path, dry_run_power=True)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            def post_and_wait(ep: str, body: dict) -> dict:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{ep}",
                    data=json.dumps(body).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    self.assertTrue(json.loads(r.read())["started"])
                deadline = time.time() + 20.0
                while time.time() < deadline:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/jobs/status", timeout=5) as r:
                        st = json.loads(r.read())
                    if not st["running"]:
                        return st
                    time.sleep(0.1)
                self.fail(f"Job {ep} timed out")

            st_img = post_and_wait("/api/images/compress", {"file_ids": [img_id], "format": "heic", "profile": "near_original"})
            self.assertEqual(st_img["phase"], "completed")
            self.assertGreater(st_img["bytes_saved"], 0)

            st_vid = post_and_wait("/api/videos/encode", {"file_ids": [vid_id], "encoder": "av1_nvenc", "profile": "near_original", "container": "mp4"})
            self.assertEqual(st_vid["phase"], "completed")
            self.assertGreater(st_vid["bytes_saved"], 0)
            self.assertTrue((media_dir / "clip.av1_nvenc.mp4").exists())

            from unittest.mock import patch
            with patch("ui.server.os.startfile") as mock_open, patch("ui.server.reveal_in_file_manager") as mock_reveal:
                for ep in ("/api/files/open", "/api/files/reveal"):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}{ep}",
                        data=json.dumps({"file_id": vid_id}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as r:
                        self.assertTrue(json.loads(r.read())["ok"])
                self.assertTrue(mock_open.called)
                mock_reveal.assert_called_once_with(media_dir / "clip.av1_nvenc.mp4")
        finally:
            server.shutdown()
            server.server_close()

    def test_reveal_in_file_manager_selects_file(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch
        from ui.server import _win_shell_reveal, reveal_in_file_manager

        sample_file = self.disk_a / "Media, Set" / "sample clip.mp4"
        sample_file.parent.mkdir(parents=True, exist_ok=True)
        sample_file.write_bytes(b"0")
        norm_sample = os.path.normpath(os.path.abspath(str(sample_file)))

        # Native shell selection succeeds -> no explorer.exe fallback needed
        with patch("ui.server.os.name", "nt"), patch("ui.server._win_shell_reveal", return_value=True) as mock_shell, patch(
            "ui.server.subprocess.Popen"
        ) as mock_popen:
            reveal_in_file_manager(sample_file)
            mock_shell.assert_called_once_with(norm_sample)
            mock_popen.assert_not_called()

        # Native shell selection fails -> fallback to explorer.exe /select,"<path>"
        with patch("ui.server.os.name", "nt"), patch("ui.server._win_shell_reveal", return_value=False) as mock_shell, patch(
            "ui.server.subprocess.Popen"
        ) as mock_popen:
            reveal_in_file_manager(sample_file)
            mock_shell.assert_called_once_with(norm_sample)
            mock_popen.assert_called_once_with(f'explorer.exe /select,"{norm_sample}"')

        # Verify _win_shell_reveal invokes SHOpenFolderAndSelectItems(pidl, 0, None, 0) cleanly
        mock_ole32 = MagicMock()
        mock_ole32.CoInitializeEx.return_value = 0
        mock_shell32 = MagicMock()
        mock_shell32.ILCreateFromPathW.return_value = 123456
        mock_shell32.SHOpenFolderAndSelectItems.return_value = 0

        with patch("ctypes.windll", SimpleNamespace(ole32=mock_ole32, shell32=mock_shell32), create=True):
            self.assertTrue(_win_shell_reveal(norm_sample))
            mock_shell32.ILCreateFromPathW.assert_called_once_with(norm_sample)
            mock_shell32.SHOpenFolderAndSelectItems.assert_called_once_with(123456, 0, None, 0)
            mock_shell32.ILFree.assert_called_once_with(123456)
            mock_ole32.CoUninitialize.assert_called_once()

    def test_scan_queue_and_shutdown_flow(self) -> None:
        from unittest.mock import patch
        from core.power import abort_windows_shutdown, schedule_windows_shutdown

        # Verify Windows shutdown & abort commands via mocked subprocess.run
        with patch("core.power.subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            ok, _ = schedule_windows_shutdown(delay_seconds=60)
            self.assertTrue(ok)
            mock_run.assert_called_with(
                ["shutdown", "/s", "/t", "60", "/c", "Smart Disk Cleaner finished scanning all queued drives."],
                capture_output=True, text=True,
            )
            ok_abort, _ = abort_windows_shutdown()
            self.assertTrue(ok_abort)
            mock_run.assert_called_with(["shutdown", "/a"], capture_output=True, text=True)

        # Prepare two queueable folders
        q1 = self.disk_a / "Q1"
        q2 = self.disk_b / "Q2"
        q1.mkdir(parents=True, exist_ok=True)
        q2.mkdir(parents=True, exist_ok=True)
        (q1 / "a.txt").write_bytes(b"hello-queue-1")
        (q2 / "b.txt").write_bytes(b"hello-queue-2")

        server = start_ui_server(host="127.0.0.1", port=0, db_path=self.db_path, dry_run_power=True)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        def post_json(ep: str, payload: dict) -> dict:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{ep}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            res_add = post_json("/api/queue/add", {"paths": [str(q1), str(q2), str(q1)]})
            self.assertEqual(len(res_add["added"]), 2)

            res_start = post_json("/api/queue/start", {"cross_drive": False, "probe_media": False, "shutdown_after": True})
            self.assertTrue(res_start["started"])

            deadline = time.time() + 15.0
            status = {}
            while time.time() < deadline:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/jobs/status", timeout=5) as resp:
                    status = json.loads(resp.read().decode("utf-8"))
                if not status["running"]:
                    break
                time.sleep(0.15)

            self.assertFalse(status["running"])
            self.assertEqual(status["phase"], "completed")
            self.assertTrue(status["shutdown_scheduled"])
            self.assertIn("shutdown /s /t 60", status["shutdown_message"])

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/queue", timeout=5) as resp:
                q_state = json.loads(resp.read().decode("utf-8"))
            self.assertEqual([it["status"] for it in q_state["items"]], ["done", "done"])

            abort_res = post_json("/api/power/abort-shutdown", {})
            self.assertTrue(abort_res["ok"])
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/queue", timeout=5) as resp:
                q_after = json.loads(resp.read().decode("utf-8"))
            self.assertFalse(q_after["shutdown_scheduled"])
        finally:
            server.shutdown()
            server.server_close()

    def test_system_library_detection_and_whitelist(self) -> None:
        from unittest.mock import patch
        from core.whitelist import detect_smart_whitelist_folder, is_system_or_library_file

        # 1. NDK / library path & extension detection
        ndk_a = self.disk_a / "android-ndk-r20b" / "platforms" / "android-29" / "arch-x86_64" / "usr" / "lib64"
        ndk_b = self.disk_a / "android-ndk-r20b" / "sysroot" / "usr" / "lib" / "x86_64-linux-android"
        ndk_a.mkdir(parents=True)
        ndk_b.mkdir(parents=True)
        libc_a = ndk_a / "libc.a"
        libc_b = ndk_b / "libc.a"
        libc_a.write_bytes(b"NDK-LIBC-STATIC" * 500)
        libc_b.write_bytes(b"NDK-LIBC-STATIC" * 500)

        self.assertTrue(is_system_or_library_file(str(libc_a), ".a"))
        self.assertEqual(detect_smart_whitelist_folder(str(libc_a)), str(self.disk_a / "android-ndk-r20b"))

        # Normal duplicate files
        norm_1 = self.disk_a / "Folder1" / "notes.bin"
        norm_2 = self.disk_a / "Folder2" / "notes.bin"
        norm_1.parent.mkdir(parents=True)
        norm_2.parent.mkdir(parents=True)
        norm_1.write_bytes(b"NORMAL-USER-DATA" * 400)
        norm_2.write_bytes(b"NORMAL-USER-DATA" * 400)

        scan_directory(self.disk_a, self.db, self.settings, volume_override=self.vol_a)
        run_duplicate_hashing(self.db, self.settings, volume_id=self.vol_a.volume_id, cross_drive=False)

        # When hide_system_libs=True (default), NDK libc.a is hidden and only notes.bin appears
        res_hidden = query_duplicate_groups(self.db, self.settings, volume_id=self.vol_a.volume_id, hide_system_libs=True)
        self.assertEqual(res_hidden["total_groups"], 1)
        self.assertEqual(res_hidden["groups"][0]["items"][0]["filename"], "notes.bin")

        # When hide_system_libs=False, both libc.a and notes.bin appear
        res_all = query_duplicate_groups(self.db, self.settings, volume_id=self.vol_a.volume_id, hide_system_libs=False)
        self.assertEqual(res_all["total_groups"], 2)

        # Whitelisting the hash removes notes.bin group
        notes_hash = res_hidden["groups"][0]["full_hash"]
        self.settings.whitelisted_hashes.append(notes_hash)
        res_after_hash_wl = query_duplicate_groups(self.db, self.settings, volume_id=self.vol_a.volume_id, hide_system_libs=True)
        self.assertEqual(res_after_hash_wl["total_groups"], 0)

        # Whitelisting the NDK folder hides libc.a even when hide_system_libs=False
        self.settings.whitelisted_paths.append(str(self.disk_a / "android-ndk-r20b"))
        res_after_folder_wl = query_duplicate_groups(self.db, self.settings, volume_id=self.vol_a.volume_id, hide_system_libs=False)
        self.assertEqual(res_after_folder_wl["total_groups"], 0)

        # HTTP whitelist endpoints (isolated from user's real settings.json)
        tmp_settings = self.tmp / "settings.json"
        with patch("config.CleanerSettings.load", return_value=CleanerSettings()), \
             patch("config.CleanerSettings.save", lambda s: s.to_dict()):
            server = start_ui_server(host="127.0.0.1", port=0, db_path=self.db_path, dry_run_power=True)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/whitelist/add",
                    data=json.dumps({"full_hash": notes_hash, "folder_path": str(self.disk_a / "android-ndk-r20b")}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    out = json.loads(r.read())
                self.assertEqual(out["added"], 2)
                self.assertIn(notes_hash, out["settings"]["whitelisted_hashes"])

                req_rm = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/whitelist/remove",
                    data=json.dumps({"clear_all": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_rm, timeout=5) as r:
                    out_rm = json.loads(r.read())
                self.assertEqual(out_rm["settings"]["whitelisted_hashes"], [])
            finally:
                server.shutdown()
                server.server_close()

    def test_video_encoded_filename_format(self) -> None:
        from core.video_encoder import _build_encoded_output_path

        vid_dir = self.disk_a / "EncodeNames"
        vid_dir.mkdir(parents=True, exist_ok=True)

        self.assertEqual(
            _build_encoded_output_path(vid_dir / "movie.avi", "av1_nvenc", "mp4").name,
            "movie.av1_nvenc.mp4",
        )
        self.assertEqual(
            _build_encoded_output_path(vid_dir / "my.trip.2025.mov", "hevc_nvenc", "mkv").name,
            "my.trip.2025.hevc_nvenc.mkv",
        )
        # Re-encoding an already tagged file replaces the old encoder tag instead of stacking
        self.assertEqual(
            _build_encoded_output_path(vid_dir / "clip.hevc_nvenc.mp4", "libsvtav1", "mp4").name,
            "clip.libsvtav1.mp4",
        )
        # Re-encoding with the same encoder targets the same filename for atomic replacement
        same_enc = vid_dir / "clip.av1_nvenc.mp4"
        same_enc.write_bytes(b"x")
        self.assertEqual(
            _build_encoded_output_path(same_enc, "av1_nvenc", "mp4"),
            same_enc,
        )
        # Collision with an unrelated pre-existing encoded file avoids overwriting it
        src_avi = vid_dir / "clip.avi"
        src_avi.write_bytes(b"orig")
        self.assertEqual(
            _build_encoded_output_path(src_avi, "av1_nvenc", "mp4").name,
            "clip_encoded.av1_nvenc.mp4",
        )

    def test_change_history_and_restore_workflows(self) -> None:
        from unittest.mock import patch

        hist_dir = self.disk_a / "HistTest"
        hist_dir.mkdir(parents=True, exist_ok=True)

        # 1. Duplicate pair for hardlink + extra junk for quarantine & strict delete + conflict test
        payload = b"HISTORY-DUP-DATA-" * 400
        keeper = hist_dir / "keep_doc.bin"
        dup_hl = hist_dir / "dup_hardlink.bin"
        junk_q = hist_dir / "old_installer_setup.exe"
        junk_del = hist_dir / "strict_temp.tmp"
        conflict_q = hist_dir / "conflict_item.txt"
        keeper.write_bytes(payload)
        dup_hl.write_bytes(payload)
        junk_q.write_bytes(b"installer-bytes" * 300)
        junk_del.write_bytes(b"temp-bytes" * 200)
        conflict_q.write_bytes(b"original-conflict-content")

        # 2. Bloated image (BMP -> WebP) + bloated video (AVI -> MP4)
        bmp_img = hist_dir / "photo_hist.bmp"
        _make_textured_image(bmp_img, (900, 700), "BMP")
        avi_vid = hist_dir / "clip_hist.avi"
        _make_test_video(avi_vid, codec="mjpeg", duration=2, extra=["-q:v", "2"])

        scan_directory(hist_dir, self.db, self.settings, volume_override=self.vol_a)
        analyze_images_in_catalog(self.db, volume_id=self.vol_a.volume_id, min_size_bytes=10_000)
        analyze_videos_in_catalog(self.db, volume_id=self.vol_a.volume_id, min_size_bytes=10_000)

        with self.db.connect() as conn:
            id_map = {
                r["filename"]: int(r["id"])
                for r in conn.execute("SELECT id, filename FROM files WHERE volume_id = ?", (self.vol_a.volume_id,)).fetchall()
            }

        # Compress image and encode video directly (verified swap -> quarantine)
        res_img = compress_single_image(id_map["photo_hist.bmp"], self.db, self.settings, format_override="webp")
        self.assertEqual(res_img["status"], "encoded")
        webp_path = Path(res_img["new_path"])
        self.assertTrue(webp_path.exists())
        self.assertFalse(bmp_img.exists())

        res_vid = encode_single_video(id_map["clip_hist.avi"], self.db, self.settings, encoder_override="av1_nvenc", profile_override="near_original")
        self.assertEqual(res_vid["status"], "encoded")
        mp4_path = Path(res_vid["new_path"])
        self.assertTrue(mp4_path.exists())
        self.assertFalse(avi_vid.exists())

        with patch("config.CleanerSettings.load", return_value=self.settings), \
             patch("config.CleanerSettings.save", lambda s: s.to_dict()):
            server = start_ui_server(host="127.0.0.1", port=0, db_path=self.db_path, dry_run_power=True)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()

            def get_json(ep: str) -> dict:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{ep}", timeout=10) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            def post_json(ep: str, body: dict) -> dict:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{ep}",
                    data=json.dumps(body).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            try:
                # Quarantine cleanup + strict delete + hardlink via HTTP
                res_q = post_json("/api/files/cleanup", {
                    "file_ids": [id_map["old_installer_setup.exe"], id_map["conflict_item.txt"]],
                    "mode": "quarantine",
                })
                self.assertEqual(res_q["processed"], 2)
                self.assertFalse(junk_q.exists())

                res_del = post_json("/api/files/cleanup", {
                    "file_ids": [id_map["strict_temp.tmp"]],
                    "mode": "delete",
                })
                self.assertEqual(res_del["processed"], 1)
                self.assertFalse(junk_del.exists())

                res_hl = post_json("/api/files/cleanup", {
                    "file_ids": [id_map["dup_hardlink.bin"]],
                    "mode": "hardlink",
                    "keeper_map": {str(id_map["dup_hardlink.bin"]): id_map["keep_doc.bin"]},
                })
                self.assertEqual(res_hl["processed"], 1)
                self.assertEqual(os.stat(dup_hl).st_ino, os.stat(keeper).st_ino)

                # Query full history & verify recorded details
                hist_all = get_json("/api/history?limit=50")
                by_src = {Path(it["source_path"]).name: it for it in hist_all["items"]}
                self.assertIn("old_installer_setup.exe", by_src)
                self.assertEqual(by_src["old_installer_setup.exe"]["state_label"], "in_quarantine")
                self.assertTrue(by_src["old_installer_setup.exe"]["can_restore"])

                self.assertEqual(by_src["strict_temp.tmp"]["state_label"], "strict_deleted")
                self.assertFalse(by_src["strict_temp.tmp"]["can_restore"])

                self.assertEqual(by_src["dup_hardlink.bin"]["state_label"], "hardlink_active")
                self.assertTrue(by_src["dup_hardlink.bin"]["can_restore"])

                self.assertEqual(by_src["photo_hist.bmp"]["state_label"], "encoded_revertible")
                self.assertEqual(by_src["photo_hist.bmp"]["bytes_after"], res_img["bytes_after"])
                self.assertEqual(by_src["photo_hist.bmp"]["bytes_saved"], res_img["bytes_saved"])

                self.assertEqual(by_src["clip_hist.avi"]["state_label"], "encoded_revertible")
                self.assertEqual(by_src["clip_hist.avi"]["bytes_after"], res_vid["bytes_after"])

                # Restore quarantined file, hardlink, image encode, and video encode
                restore_res = post_json("/api/history/restore", {
                    "action_ids": [
                        by_src["old_installer_setup.exe"]["id"],
                        by_src["dup_hardlink.bin"]["id"],
                        by_src["photo_hist.bmp"]["id"],
                        by_src["clip_hist.avi"]["id"],
                    ],
                })
                self.assertEqual(restore_res["restored"], 4)
                self.assertEqual(restore_res["errors"], [])

                self.assertTrue(junk_q.exists())
                self.assertNotEqual(os.stat(dup_hl).st_ino, os.stat(keeper).st_ino)
                self.assertEqual(dup_hl.read_bytes(), payload)
                self.assertTrue(bmp_img.exists())
                self.assertFalse(webp_path.exists())
                self.assertTrue(avi_vid.exists())
                self.assertFalse(mp4_path.exists())

                # Conflict test: create a different file at conflict_item.txt, verify error mode then rename mode
                conflict_q.write_bytes(b"new-occupant")
                cid = by_src["conflict_item.txt"]["id"]
                err_res = post_json("/api/history/restore", {"action_ids": [cid], "conflict_mode": "error"})
                self.assertEqual(err_res["restored"], 0)
                self.assertTrue(any("already exists" in e for e in err_res["errors"]))

                ren_res = post_json("/api/history/restore", {"action_ids": [cid], "conflict_mode": "rename"})
                self.assertEqual(ren_res["restored"], 1)
                self.assertEqual(conflict_q.read_bytes(), b"new-occupant")
                renamed_path = Path(ren_res["results"][0]["restored_path"])
                self.assertTrue(renamed_path.exists())
                self.assertEqual(renamed_path.read_bytes(), b"original-conflict-content")

                # Re-quarantine junk_q then flush quarantine -> verify purge is logged & marks original purged
                with self.db.connect() as conn:
                    junk_id = int(conn.execute("SELECT id FROM files WHERE filename = 'old_installer_setup.exe'").fetchone()["id"])
                post_json("/api/files/cleanup", {"file_ids": [junk_id], "mode": "quarantine"})
                flush_res = post_json("/api/quarantine/flush", {})
                self.assertGreater(flush_res["freed_bytes"], 0)

                hist_purged = get_json("/api/history?status=purged")
                self.assertGreaterEqual(hist_purged["total_items"], 1)
                self.assertEqual(hist_purged["items"][0]["state_label"], "purged")

                # Filter & CSV export check
                hist_restores = get_json("/api/history?action_type=restore&q=clip_hist")
                self.assertEqual(hist_restores["total_items"], 1)
                self.assertEqual(hist_restores["items"][0]["action_type"], "restore_encode")

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/history/export?format=csv", timeout=10) as csv_resp:
                    self.assertEqual(csv_resp.status, 200)
                    csv_text = csv_resp.read().decode("utf-8")
                    self.assertIn("action_type,status", csv_text)
                    self.assertIn("quarantine_flush", csv_text)
            finally:
                server.shutdown()
                server.server_close()

    def test_multi_request_encode_queue_with_different_settings(self) -> None:
        media_dir = self.disk_a / "EncodeQueueTest"
        media_dir.mkdir(exist_ok=True)
        vid_a = media_dir / "vid_a.avi"
        vid_b = media_dir / "vid_b.avi"
        vid_c = media_dir / "vid_c.avi"
        vid_d = media_dir / "vid_d.avi"
        img_a = media_dir / "img_a.bmp"
        img_b = media_dir / "img_b.bmp"

        _make_test_video(vid_a, codec="mjpeg", duration=4, extra=["-q:v", "2"])
        _make_test_video(vid_b, codec="mjpeg", duration=3, extra=["-q:v", "2"])
        _make_test_video(vid_c, codec="mjpeg", duration=2, extra=["-q:v", "2"])
        _make_test_video(vid_d, codec="mjpeg", duration=2, extra=["-q:v", "2"])
        _make_textured_image(img_a, (1000, 800), "BMP")
        _make_textured_image(img_b, (1000, 800), "BMP")

        scan_directory(media_dir, self.db, self.settings, volume_override=self.vol_a)
        analyze_videos_in_catalog(self.db, volume_id=self.vol_a.volume_id, min_size_bytes=10_000)
        analyze_images_in_catalog(self.db, volume_id=self.vol_a.volume_id, min_size_bytes=10_000)

        vid_by_name = {
            it["filename"]: it["id"]
            for it in query_video_candidates(self.db, volume_id=self.vol_a.volume_id)["items"]
        }
        img_by_name = {
            it["filename"]: it["id"]
            for it in query_image_candidates(self.db, volume_id=self.vol_a.volume_id)["items"]
        }

        server = start_ui_server(host="127.0.0.1", port=0, db_path=self.db_path, dry_run_power=True)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        def post_json(ep: str, payload: dict) -> dict:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{ep}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                return json.loads(resp.read().decode("utf-8"))

        def get_json(ep: str) -> dict:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{ep}", timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            # Rapidly send multiple encode requests with different settings without hitting 409 error
            r1 = post_json("/api/videos/encode", {
                "file_ids": [vid_by_name["vid_a.avi"]],
                "encoder": "av1_nvenc",
                "profile": "near_original",
                "container": "mp4",
            })
            self.assertTrue(r1["started"])
            self.assertTrue(r1["queued"])
            self.assertEqual(r1["added_count"], 1)

            r2 = post_json("/api/videos/encode", {
                "file_ids": [vid_by_name["vid_b.avi"]],
                "encoder": "hevc_nvenc",
                "profile": "space_saver",
                "container": "mkv",
            })
            self.assertTrue(r2["queued"])
            self.assertEqual(r2["added_count"], 1)

            r3 = post_json("/api/videos/encode", {
                "file_ids": [vid_by_name["vid_c.avi"]],
                "encoder": "libx265",
                "profile": "near_original",
                "container": "mp4",
            })
            self.assertTrue(r3["queued"])
            self.assertEqual(r3["added_count"], 1)

            # Duplicate active file_id should be safely skipped rather than double-encoded
            r_dup = post_json("/api/videos/encode", {
                "file_ids": [vid_by_name["vid_c.avi"]],
                "encoder": "libx265",
                "profile": "near_original",
                "container": "mp4",
            })
            self.assertEqual(r_dup["added_count"], 0)
            self.assertEqual(r_dup["skipped_count"], 1)

            # Queue vid_d then remove it while still pending
            r4 = post_json("/api/videos/encode", {
                "file_ids": [vid_by_name["vid_d.avi"]],
                "encoder": "av1_nvenc",
                "profile": "near_original",
                "container": "mp4",
            })
            self.assertEqual(r4["added_count"], 1)
            vid_d_qid = r4["added"][0]["id"]
            rm_res = post_json("/api/videos/queue/remove", {"id": vid_d_qid})
            self.assertTrue(rm_res["removed"])

            # Queue image compressions with different settings while video queue is running
            ri1 = post_json("/api/images/compress", {
                "file_ids": [img_by_name["img_a.bmp"]],
                "format": "webp",
                "profile": "near_original",
            })
            self.assertTrue(ri1["queued"])
            self.assertEqual(ri1["added_count"], 1)

            ri2 = post_json("/api/images/compress", {
                "file_ids": [img_by_name["img_b.bmp"]],
                "format": "avif",
                "profile": "space_saver",
            })
            self.assertTrue(ri2["queued"])
            self.assertEqual(ri2["added_count"], 1)

            # Wait for chained video + image queues to complete
            deadline = time.time() + 45.0
            status = {}
            while time.time() < deadline:
                status = get_json("/api/jobs/status")
                if not status["running"] and status["video_queue_pending"] == 0 and status["image_queue_pending"] == 0:
                    break
                time.sleep(0.15)

            self.assertFalse(status["running"])
            self.assertEqual(status["phase"], "completed")

            # Verify each item was encoded using its own queued settings
            self.assertTrue((media_dir / "vid_a.av1_nvenc.mp4").exists())
            self.assertTrue((media_dir / "vid_b.hevc_nvenc.mkv").exists())
            self.assertTrue((media_dir / "vid_c.libx265.mp4").exists())
            self.assertTrue(vid_d.exists())
            self.assertFalse((media_dir / "vid_d.av1_nvenc.mp4").exists())

            self.assertTrue((media_dir / "img_a.webp").exists())
            self.assertTrue((media_dir / "img_b.avif").exists())

            vq = get_json("/api/videos/queue")
            self.assertEqual([it["status"] for it in vq["items"]], ["done", "done", "done"])
            clr = post_json("/api/videos/queue/clear", {})
            self.assertEqual(clr["queue"]["items"], [])
        finally:
            server.shutdown()
            server.server_close()

    def test_scan_plus_encode_cross_queue_and_shutdown_after_all_jobs(self) -> None:
        from unittest.mock import patch
        from core.power import schedule_windows_shutdown

        pre_dir = self.disk_a / "PreMedia"
        scan1 = self.disk_a / "Scan1"
        scan2 = self.disk_a / "Scan2"
        scan3 = self.disk_a / "Scan3"
        for d in (pre_dir, scan1, scan2, scan3):
            d.mkdir(parents=True, exist_ok=True)

        pre_vid = pre_dir / "pre_vid.avi"
        pre_img = pre_dir / "pre_img.bmp"
        _make_test_video(pre_vid, codec="mjpeg", duration=2, extra=["-q:v", "2"])
        _make_textured_image(pre_img, (1000, 800), "BMP")
        _make_test_video(scan1 / "s1_vid.avi", codec="mjpeg", duration=1, extra=["-q:v", "2"])
        (scan2 / "s2.txt").write_bytes(b"scan2-content")
        (scan3 / "s3.txt").write_bytes(b"scan3-content")

        scan_directory(pre_dir, self.db, self.settings, volume_override=self.vol_a)
        analyze_videos_in_catalog(self.db, volume_id=self.vol_a.volume_id, min_size_bytes=10_000)
        analyze_images_in_catalog(self.db, volume_id=self.vol_a.volume_id, min_size_bytes=10_000)
        vid_id = query_video_candidates(self.db, volume_id=self.vol_a.volume_id)["items"][0]["id"]
        img_id = query_image_candidates(self.db, volume_id=self.vol_a.volume_id)["items"][0]["id"]

        shutdown_snapshots: list[dict] = []

        def spy_shutdown(delay_seconds: int = 60, dry_run: bool = False):
            with self.db.connect() as conn:
                rels = [r["rel_path"] for r in conn.execute("SELECT rel_path FROM files").fetchall()]
            shutdown_snapshots.append({
                "vid_exists": (pre_dir / "pre_vid.av1_nvenc.mp4").exists(),
                "img_exists": (pre_dir / "pre_img.webp").exists(),
                "scan2_indexed": any("Scan2" in p for p in rels),
                "scan3_indexed": any("Scan3" in p for p in rels),
            })
            return schedule_windows_shutdown(delay_seconds=delay_seconds, dry_run=dry_run)

        server = start_ui_server(host="127.0.0.1", port=0, db_path=self.db_path, dry_run_power=True)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        def post_json(ep: str, payload: dict) -> dict:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{ep}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                return json.loads(resp.read().decode("utf-8"))

        def get_json(ep: str) -> dict:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{ep}", timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            with patch("ui.server.schedule_windows_shutdown", side_effect=spy_shutdown):
                # Start Scan1 with shutdown_after=True
                r_scan1 = post_json("/api/jobs/scan", {
                    "target_path": str(scan1),
                    "cross_drive": False,
                    "probe_media": True,
                    "shutdown_after": True,
                })
                self.assertTrue(r_scan1["started"])

                # While Scan1 (or queued work) is running, queue Scan2 via /api/jobs/scan,
                # Scan3 via /api/queue/add + /api/queue/start, plus video encode + image compress!
                r_scan2 = post_json("/api/jobs/scan", {
                    "target_path": str(scan2),
                    "cross_drive": False,
                    "probe_media": False,
                })
                self.assertTrue(r_scan2["ok"])

                post_json("/api/queue/add", {"paths": [str(scan3)]})
                r_qstart = post_json("/api/queue/start", {
                    "cross_drive": False,
                    "probe_media": False,
                })
                self.assertTrue(r_qstart["ok"])

                r_vid = post_json("/api/videos/encode", {
                    "file_ids": [vid_id],
                    "encoder": "av1_nvenc",
                    "profile": "near_original",
                    "container": "mp4",
                })
                self.assertTrue(r_vid["queued"])

                r_img = post_json("/api/images/compress", {
                    "file_ids": [img_id],
                    "format": "webp",
                    "profile": "near_original",
                })
                self.assertTrue(r_img["queued"])

                deadline = time.time() + 45.0
                status = {}
                while time.time() < deadline:
                    status = get_json("/api/jobs/status")
                    if (
                        not status["running"]
                        and status["queue_pending"] == 0
                        and status["video_queue_pending"] == 0
                        and status["image_queue_pending"] == 0
                    ):
                        break
                    time.sleep(0.15)

                self.assertFalse(status["running"])
                self.assertEqual(status["phase"], "completed")
                self.assertTrue(status["shutdown_scheduled"])
                self.assertIn("shutdown /s /t 60", status["shutdown_message"])

                # Verify shutdown ran exactly ONCE, and ONLY AFTER scan + video + image jobs all finished!
                self.assertEqual(len(shutdown_snapshots), 1)
                self.assertTrue(shutdown_snapshots[0]["vid_exists"])
                self.assertTrue(shutdown_snapshots[0]["img_exists"])
                self.assertTrue(shutdown_snapshots[0]["scan2_indexed"])
                self.assertTrue(shutdown_snapshots[0]["scan3_indexed"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
