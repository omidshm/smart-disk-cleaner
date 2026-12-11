# Smart Disk Cleaner

A local-first **multi-HDD cataloger, smart duplicate/version/clutter finder, disk SMART diagnostics monitor, and 1-by-1 safe image/video optimizer** built for large drives where valuable personal files, projects, photos, and videos are mixed with duplicates and bloat.

> **License:** GNU Affero General Public License v3.0 ([LICENSE](LICENSE))

---

## Why This Exists

Cleaning multi-terabyte drives safely is hard when:
- Valuable photos, project archives, and raw footage sit next to downloaded installers, old APKs, and duplicate backups across several HDDs (some plugged in only occasionally, some with `< 20 GB` free).
- Naive duplicate finders thrash slow mechanical HDDs or try to delete compiler/SDK libraries (`android-ndk`, `.a`, `.so`, `.dll`, toolchains).
- Phone camera JPEGs, PNG screenshots, and unencoded/high-bitrate videos waste hundreds of gigabytes, yet bulk re-encoding without strict verification risks broken files or lost EXIF/timestamps.

**Smart Disk Cleaner** scans read-only into a central SQLite catalog first, lets you review everything in a fast local web dashboard, and replaces or quarantines items safely 1-by-1.

---

## Features

### Multi-HDD Catalog & Smart Scanning
- **Persistent Multi-Drive SQLite Catalog (`WAL` mode):** Indexes files by **Windows Volume Serial Number** (`GetVolumeInformationW`), so unplugging USB HDDs or changing drive letters preserves cross-drive duplicate detection and clearly marks **Online** vs **Offline** disks.
- **Physical Disk Grouping & Parallel Queue:** Uses `IOCTL_STORAGE_GET_DEVICE_NUMBER` + Windows Storage metadata to detect physical drives, label **SSDs** vs **HDDs**, show volume names and free space, run partitions on the **same** physical HDD sequentially (zero head thrashing), and scan **different** physical HDDs in parallel.
- **Scan Queue & Auto-Shutdown:** Queue multiple drives (or all HDDs in 1 click) and optionally schedule a clean Windows shutdown (`60s` grace countdown + WAL checkpoint + Abort button) once all queued scans finish.

### Duplicate, Version & Clutter Discovery
- **4-Stage Exact Duplicate Funnel:** Size grouping → 64 KB head/middle/tail `blake2b` partial hash → C-level `hashlib.file_digest` full `blake2b` hash → SQLite cache, sorted sequentially by directory path with optional **Turbo Multi-Thread Hashing** and configurable minimum file size (`1 KB` / `100 KB` / `1 MB`).
- **Smart Keeper Scoring, Hardlinks & Page-Only Cleaning:** Automatically recommends the best copy to keep, supports NTFS hardlinks on the same volume, and provides **Clear Page Selection** + **Clean Page Selected (N)** so only reviewed items on the active page are touched.
- **Semantic Version & Name-Similarity Grouping:** Groups files like `app_v1.0.0.apk`, `app_v1.1.0.apk`, and `app_v1.10.0.apk` using semantic version comparison while keeping architecture tags (`x64` vs `arm64`) separate.
- **System / SDK / Library Protection & Per-Block Whitelists:** Auto-detects and hides `.a`, `.so`, `.lib`, `.dll`, `.pdb`, `.h`, `android-ndk`, `sysroot`, `toolchains`, `site-packages`, etc., with 1-click **Whitelist Block** and **Whitelist Folder** (auto-detecting SDK roots like `android-ndk-r20b`).
- **Explainable 0–100 Trash Radar:** Ranks re-downloadable installers (`.apk`, `.exe` setups, `.msi`, public OS `.iso`), redundant archives sitting next to extracted folders, clutter paths, and OS temp junk while shielding camera originals (`IMG_`, `VID_`, `DSC_`, `PXL_`, `DJI_`) and protected folders.

### 1-by-1 Safe Video & Image Optimization
- **Video Optimizer (`av1_nvenc`, `hevc_nvenc`, `libsvtav1`, `libx265`):** Uses `ffprobe` bitrate & Bits-Per-Pixel (BPP) scoring to target bloated/unencoded videos and skip already-efficient `av1`/`hevc` files. Offers **Near-Original** and **Space-Saver** profiles, `.mp4`/`.mkv` control, live FFmpeg `%` progress, `ffprobe` duration check, optional `libvmaf` quality gate, minimum savings gate, and timestamp/metadata preservation.
- **Image Optimizer (`HEIC`, `WebP`, `AVIF`, `Optimized JPEG`):** Uses fast C-backed `pillow-heif`, `Pillow` (`libwebp` / `libjpeg-turbo`), and `pillow-avif-plugin`. Skips already-compact photos via BPP, protects Camera RAW negatives (`.dng`, `.cr2`, `.nef`, `.arw`), preserves EXIF/GPS/ICC/timestamps, and checks dimensions + **SSIM** + minimum savings before swapping.
- **Low-Space Safety (~20 GB Free Disks):** Supports cross-drive temp staging (`resolve_staging_dir`), a **Rolling Quarantine Buffer** (capped in GB), **Strict 1-by-1 Verified Swap**, and instant restore from `_SMART_CLEANER_QUARANTINE`.

### Disk Health & SMART Diagnostics + Smooth Local Web UI
- **Diagnostics Tab:** Reads zero-admin NVMe SMART telemetry (`DeviceIoControl` Log Page `0x02`: Remaining Life %, Available Spare %, Temperature & thresholds, Total Written/Read TB, Power-On Hours, Power Cycles, Unsafe Shutdowns, Media Errors), Windows `Get-PhysicalDisk` health, low-space partition alerts (`< 20 GB`), and Admin ATA SMART / `StorageReliabilityCounter` metrics for SATA/USB HDDs.
- **Local Web Dashboard:** Paginated tables, SSD-cached lazy WebP thumbnails (`data/thumbs`), **Open** & **Browse in File Explorer** icon buttons on media rows, live terminal debug logs, and automatic port-fallback starting at `127.0.0.1:42817`.

---

## Prerequisites

- **Python 3.11+** (tested on Python 3.12.4)
- **FFmpeg & FFprobe** available on `PATH` (for video probing, encoding, video thumbnails, and optional `libvmaf`)
- **OS:** Currently built for **Windows** (10/11). NVIDIA RTX GPU recommended for `av1_nvenc` / `hevc_nvenc`, though CPU encoders (`libsvtav1`, `libx265`) also work.

---

## Installation & Running

### 1. Clone & Install Dependencies
```powershell
git clone https://github.com/omidshm/smart-disk-cleaner.git
cd smart-disk-cleaner
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```
Or install in editable project mode (registers the `smart-disk-cleaner` command):
```powershell
pip install -e .
```

### 2. Launch the Web Dashboard
Double-click **`Start_Smart_Cleaner.bat`**, or run:
```powershell
python smart_cleaner.py ui
# or if installed via pip install -e .:
smart-disk-cleaner ui
```
The terminal stays open to show live debug logs while the dashboard opens at `http://127.0.0.1:42817` (automatically increments to the next free port if busy).

> **Tip for HDD SMART Details:** Right-click `Start_Smart_Cleaner.bat` → **Run as administrator** if you want full SATA/USB HDD SMART temperatures and bad-sector counters in the **Diagnostics** tab (NVMe SSD SMART works without admin).

### 3. CLI Usage Examples
```powershell
# Scan one or more drives sequentially and shut down PC 60s after completion
python smart_cleaner.py scan D:\ E:\ F:\ --shutdown

# Inspect results from CLI
python smart_cleaner.py dupes
python smart_cleaner.py similar
python smart_cleaner.py trash --min-score 60

# Run 1-by-1 media optimization from CLI
python smart_cleaner.py encode-videos --encoder av1_nvenc --profile near_original --limit 10
python smart_cleaner.py encode-images --format heic --profile near_original --limit 50
```

### 4. Run Automated Sandbox Tests
All tests run inside isolated temporary directories and never modify real drives or shut down the PC:
```powershell
python tests/test_sandbox.py
```

---

## Roadmap

- [ ] **Cross-OS Compatibility:** Abstract Windows-specific storage/SMART/power/explorer helpers (`core/catalog.py`, `core/diagnostics.py`, `core/power.py`, `ui/server.py`) to support **Linux** (`lsblk`, `smartctl`, `systemctl poweroff`, `xdg-open`) and **macOS** (`diskutil`, `osascript`, `open`).
- [ ] **Automated Releases & Installers:** GitHub Actions CI workflow (running sandbox tests across Python versions), standalone bundled binaries (`PyInstaller` / `Nuitka`), and native Windows/Linux/macOS installers with bundled FFmpeg setup.
- [ ] **Optional Perceptual Media Similarity:** Near-duplicate photo (`pHash`) and duplicate-resolution video detection for manual review.
