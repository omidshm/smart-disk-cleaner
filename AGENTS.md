# AI Agent Guide — Smart Disk Cleaner

This file provides high-signal context, architecture conventions, safety invariants, and cross-OS porting seams for AI coding agents working on `smart-disk-cleaner`. For detailed SQLite schemas, dataflows, and API contracts, see [docs/architecture.md](docs/architecture.md).

---

## 1. Project Overview & Tech Stack

- **Language / Runtime:** Python `>=3.11`, standard-library `sqlite3` (WAL mode) + `http.server.ThreadingHTTPServer` (`allow_reuse_address = False`), vanilla HTML/CSS/JS frontend (`ui/static/`).
- **External Dependencies:** `Pillow`, `pillow-heif`, `pillow-avif-plugin`, plus system `ffmpeg` / `ffprobe` on `PATH`.
- **Packaging:** `pyproject.toml` (`setuptools`) using root-level modules `smart_cleaner.py`, `config.py`, and packages `core/`, `ui/`.

---

## 2. Directory & Module Map

```text
smart-disk-cleaner/
├── smart_cleaner.py          # CLI entry point & UI launcher
├── config.py                 # CleanerSettings dataclass, extensions, defaults (port 42817)
├── pyproject.toml            # Package metadata, console script, dependencies
├── requirements.txt
├── Start_Smart_Cleaner.bat   # Windows launcher keeping debug terminal visible
├── core/
│   ├── logger.py             # Timestamped stdout logger ('smart_cleaner')
│   ├── catalog.py            # VolumeInfo, physical disk / SSD detection, CatalogDB (WAL + _write_lock)
│   ├── scanner.py            # os.scandir walker, reparse-point skip, archive-sibling detection
│   ├── duplicates.py         # 4-stage duplicate funnel (file_digest, multithread, keeper scoring)
│   ├── similarity.py         # Semantic version parser + variant-aware name similarity grouping
│   ├── trash_ranker.py       # Explainable 0-100 obsolescence/clutter scoring
│   ├── whitelist.py          # System/SDK/NDK library detection + folder/hash whitelist matching
│   ├── safety.py             # Staging dir, rolling/strict/quarantine disposal, NTFS hardlinks
│   ├── power.py              # Shared run_full_scan_pipeline + Windows shutdown/abort helpers
│   ├── diagnostics.py        # NVMe IOCTL SMART, ATA SMART, StorageReliabilityCounter, space alerts
│   ├── thumbs.py             # SSD-cached WebP thumbnail generator (data/thumbs/)
│   ├── video_analyzer.py     # ffprobe stream probing + BPP bloat scoring
│   ├── video_encoder.py      # 1-by-1 ffmpeg encoder (av1_nvenc/hevc_nvenc/libsvtav1/libx265) + gates
│   ├── image_analyzer.py     # Pillow header BPP bloat scoring
│   └── image_encoder.py      # 1-by-1 HEIC/WebP/AVIF/JPEG optimizer + SSIM/EXIF/savings gates
├── ui/
│   ├── server.py             # ExclusiveThreadingHTTPServer, JobManager, ScanQueueManager, JSON API
│   └── static/               # Vanilla SPA (index.html, styles.css, app.js)
├── tests/
│   └── test_sandbox.py       # End-to-end isolated sandbox unittest suite
└── docs/
    └── architecture.md       # DB schema, pipeline diagrams, full REST API reference
```

---

## 3. Non-Negotiable Invariants

1. **Safety-First File Mutation:**
   - Never delete or overwrite an original media file before encoding finishes, `ffprobe`/Pillow decode succeeds, quality gates (`SSIM` / optional `libvmaf`) pass, and the savings gate passes (`video_min_savings_pct`, `image_min_savings_pct`).
   - Always route deletions through `core/safety.py:dispose_original()` so `rolling`, `strict`, and `quarantine` modes, `_SMART_CLEANER_QUARANTINE`, and `actions_log` stay consistent.
   - Preserve file `mtime`/`atime` (`copy_timestamps`) and image EXIF/ICC metadata.
2. **SQLite Concurrency:**
   - `CatalogDB.connect()` is a `@contextmanager` that commits/rolls back and closes the connection. Never hold long-lived open connections across HTTP threads.
   - All multi-threaded or parallel physical-disk writes MUST acquire `db._write_lock` (use `db.executemany_write()` or `with db._write_lock, db.connect() as conn:`).
   - Call `db.checkpoint()` before scheduling OS shutdown.
3. **Never Commit Personal Runtime State:**
   - `data/` (`catalog.db`, `settings.json`, `thumbs/`) and `_SMART_CLEANER_QUARANTINE/` are gitignored and may hold gigabytes of private user disk indexes. Keep tests isolated in `tempfile.mkdtemp()` and mock `CleanerSettings.load`/`save` when testing `/api/settings` or `/api/whitelist/*` over HTTP.
4. **Windows Port & Subprocess Hygiene:**
   - Keep `ExclusiveThreadingHTTPServer.allow_reuse_address = False` and incremental port fallback from `DEFAULT_UI_PORT` (`42817`).
   - Never execute real OS shutdowns or launch GUI players/Explorer in tests; use `dry_run_power=True` and mock `os.startfile` / `subprocess.Popen` / `subprocess.run`.
5. **UI Performance & Page Scoping:**
   - Keep tables/lists paginated (`PAGE_SIZE = 40`), below-fold rows tagged with `.deferred-row` (`content-visibility: auto` + `contain-intrinsic-size`), and thumbnails served lazily from `data/thumbs/`.
   - Destructive cleanups in Duplicates / Similar / Trash MUST apply only to checked items on the active page.

---

## 4. Cross-OS Porting Seams (Future Linux / macOS Support)

Currently, Windows-specific code is isolated to these exact locations (target them cleanly behind `os.name` or a `core/platform/` adapter when adding Linux/macOS):
- `core/catalog.py`: `get_physical_disk_number()`, `get_physical_disk_hardware_map()`, `get_seek_penalty()`, and `GetVolumeInformationW` inside `get_volume_info()`. (Linux equivalents: `lsblk -J`, `/sys/block/*/queue/rotational`, `blkid` UUID; macOS: `diskutil info -plist`).
- `core/scanner.py`: `_is_reparse_point()` checks `FILE_ATTRIBUTE_REPARSE_POINT` alongside `stat.S_ISLNK`.
- `core/diagnostics.py`: `is_windows_admin()`, `read_nvme_smart()`, `read_ata_smart()`, `_query_windows_storage_disks()` (`Get-PhysicalDisk`). (Cross-OS path: `smartctl -j` / `nvme-cli` / `/sys/class/hwmon`).
- `core/power.py`: `schedule_windows_shutdown()` (`shutdown /s /t`), `abort_windows_shutdown()` (`shutdown /a`).
- `ui/server.py`: `list_mounted_drives()` iterates `A:\`–`Z:\`; `/api/files/open` and `/api/files/reveal` use `os.startfile` and `explorer.exe /select,"..."`.

---

## 5. Verification Command

Always run the sandbox test suite after edits:
```powershell
python tests/test_sandbox.py
```
To test CLI parsing without scanning real disks:
```powershell
python smart_cleaner.py --help
```
