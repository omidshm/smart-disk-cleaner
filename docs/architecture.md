# Architecture & Reference Documentation

This document details the internal data model, processing pipelines, HTTP API, and configuration schema for **Smart Disk Cleaner**.

---

## 1. SQLite Catalog Schema (`core/catalog.py`)

The central database (`data/catalog.db` by default) uses SQLite `WAL` mode (`PRAGMA journal_mode=WAL;`, `PRAGMA synchronous=NORMAL;`).

```mermaid
erDiagram
    VOLUMES ||--o{ FILES : contains
    VOLUMES ||--o{ SCANS : tracks
    VOLUMES {
        text volume_id PK "Windows serial XXXX-XXXX or VIRT-..."
        text label
        text drive_letter
        text fs_type
        integer total_bytes
        integer free_bytes
        text root_path
        integer physical_disk "PhysicalDrive index (nullable)"
        text media_type "SSD | HDD | Disk"
        text disk_model
        real last_scan_at
    }
    FILES {
        integer id PK
        text volume_id
        text rel_path "UNIQUE(volume_id, rel_path)"
        text parent_rel
        text filename
        text ext
        text category "video|image|raw_image|installer|archive|document|audio|junk|other"
        integer size
        integer mtime_ns
        integer ctime_ns
        integer atime_ns
        text partial_hash "16-byte blake2b (start+mid+end 64KB)"
        text full_hash "32-byte blake2b"
        integer has_extracted_sibling
        integer trash_score "0-100"
        text trash_reasons "JSON list"
        text media_meta "JSON metadata"
        real bloat_score
        integer est_saved_bytes
        text media_status "pending|candidate|skipped_optimal|encoded|probe_failed"
        integer last_scan_id
    }
    ACTIONS_LOG {
        integer id PK
        real created_at
        text action_type
        text volume_id
        text source_path
        text dest_path
        integer bytes_before
        integer bytes_after
        integer bytes_saved
        text status "done|restored|purged"
        text details "JSON"
        real restored_at
        real purged_at
    }
```

### Key Indexes
- `idx_files_size` on `files(size)` — Stage 1 duplicate grouping
- `idx_files_partial` on `files(size, partial_hash)` — Stage 2 collision lookup
- `idx_files_full_hash` on `files(full_hash)` — Stage 3 duplicate group queries
- `idx_files_vol_cat` on `files(volume_id, category)` — per-drive media/category queries
- `idx_files_trash` on `files(trash_score DESC, size DESC)`
- `idx_files_bloat` on `files(category, bloat_score DESC, est_saved_bytes DESC)`

---

## 2. Core Pipelines

### A. Parallel Physical-Disk Scan Queue & 4-Stage Duplicate Funnel
```mermaid
flowchart LR
    Q[Scan Queue] --> G{parallel_physical_disks?}
    G -->|Yes| L[Group by PhysicalDrive ID]
    L --> W1[Lane Disk 0: Sequential]
    L --> W2[Lane Disk 6: D -> J -> K -> L]
    G -->|No| SEQ[Single Sequential Worker]
    W1 & W2 & SEQ --> S1[Stage 1: Size Collisions]
    S1 --> S2[Stage 2: 3x64KB Partial Blake2b]
    S2 --> S3[Stage 3: 4MB C file_digest Full Blake2b]
    S3 --> S4[SQLite Cache + Whitelist Filter]
```

### B. Atomic 1-by-1 Media Optimization Pipeline
```mermaid
flowchart LR
    C[Candidate Image/Video] --> ST[Resolve Staging Dir]
    ST --> ENC[Encode to Temp File]
    ENC --> DEC[Verify via ffprobe / Pillow]
    DEC --> QG[Quality Gate: SSIM or VMAF]
    QG --> SG[Savings Gate >= min_savings_pct]
    SG -->|Pass| SWAP[Copy Timestamps -> Dispose Original -> Move Temp to Final]
    SG -->|Fail| KEEP[Discard Temp -> Mark skipped_optimal]
```

---

## 3. HTTP API Surface (`ui/server.py`)

| Method | Endpoint | Purpose |
| :--- | :--- | :--- |
| `GET` | `/` and `/static/*` | Serves SPA (`index.html`, `styles.css`, `app.js`) |
| `GET` | `/api/drives` | Lists mounted drives + `physical_groups` (SSD/HDD, model, volume labels) |
| `GET` | `/api/diagnostics` | Physical disk health, NVMe/ATA SMART telemetry, partition space warnings |
| `GET` | `/api/overview` | Cataloged volumes, category totals, top 20 folders, quarantine usage, recent logs |
| `GET` | `/api/duplicates` | Paginated exact duplicate groups (`volume_id`, `cross_drive`, `hide_sys`, `limit`, `offset`) |
| `GET` | `/api/similar` | Paginated semantic version & name-similarity families |
| `GET` | `/api/trash` | Paginated trash candidates (`min_score`) |
| `GET` | `/api/videos` / `/api/images` | Paginated media bloat candidates (`status`, `limit`, `offset`) |
| `GET` | `/api/thumb/<file_id>` | Lazy SSD-cached WebP thumbnail (`data/thumbs/`) |
| `GET` | `/api/quarantine` | Lists files currently in online `_SMART_CLEANER_QUARANTINE` folders |
| `GET` | `/api/history` | Paginated persistent change history (`action_type`, `status`, `q`, `volume_id`, `limit`, `offset`) |
| `GET` | `/api/history/export` | Export filtered change history as CSV or JSON (`format=csv\|json`) |
| `GET`/`POST` | `/api/settings` | Read/save `CleanerSettings` (`data/settings.json`) |
| `GET` | `/api/jobs/status` | Active background job progress, `item_percent`, `bytes_saved`, shutdown state |
| `POST` | `/api/jobs/scan` | Run full scan pipeline on one target path (auto-queues if another job is active) |
| `POST` | `/api/jobs/cancel` | Cancel running job & pending queue items, disable pending shutdown |
| `POST` | `/api/jobs/shutdown-after` | Toggle `shutdown_after` live (schedules Windows shutdown after all queued jobs finish) |
| `POST` | `/api/queue/add`, `/remove`, `/clear`, `/start` | Manage and execute multi-drive scan queue |
| `POST` | `/api/power/abort-shutdown` | Run `shutdown /a` on Windows |
| `POST` | `/api/files/cleanup` | Quarantine, strict-delete, or NTFS-hardlink selected `file_ids` |
| `POST` | `/api/files/open`, `/api/files/reveal` | Open file in default OS viewer or highlight in File Explorer |
| `POST` | `/api/videos/encode` | Enqueue 1-by-1 video encoding requests (`encoder`, `profile`, `container`) and process sequentially |
| `GET`/`POST` | `/api/videos/queue`, `/queue/remove`, `/queue/clear` | Inspect, remove pending items from, or clear the video encode queue |
| `POST` | `/api/images/compress` | Enqueue 1-by-1 image compression requests (`format`, `profile`) and process sequentially |
| `GET`/`POST` | `/api/images/queue`, `/queue/remove`, `/queue/clear` | Inspect, remove pending items from, or clear the image compress queue |
| `POST` | `/api/whitelist/add`, `/remove` | Manage `whitelisted_hashes`, `whitelisted_similar_keys`, `whitelisted_paths` |
| `POST` | `/api/quarantine/restore`, `/flush` | Restore or permanently empty quarantine |
| `POST` | `/api/history/restore` | Undo/restore logged cleanup, encode, or hardlink actions (`action_ids`, `remove_encoded`, `conflict_mode`) |

---

## 4. Configuration (`config.py:CleanerSettings`)

Persisted in `data/settings.json` (gitignored). Defaults:
- **UI Port:** `DEFAULT_UI_PORT = 42817` (increments on bind conflict; `allow_reuse_address = False`).
- **Safety:** `safety_mode = "rolling"`, `quarantine_buffer_gb = 5.0`, `staging_dir = ""` (auto-uses local temp if target drive has `< 25 GB` free).
- **Duplicates & Whitelists:** `min_duplicate_bytes = 1024`, `hide_system_libraries = True`, `multithread_hashing = False`, `hash_threads = 4`, `parallel_physical_disks = False`.
- **Video Defaults:** `video_encoder = "av1_nvenc"`, `video_profile = "near_original"`, `video_container = "mp4"`, `video_min_savings_pct = 20.0`, `video_min_vmaf = 92.0`.
- **Image Defaults:** `image_photo_format = "heic"`, `image_graphic_format = "webp"`, `image_profile = "near_original"`, `image_min_savings_pct = 20.0`, `image_min_ssim = 0.94`.
