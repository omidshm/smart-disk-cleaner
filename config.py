"""Configuration defaults and user-editable settings for Smart Disk Cleaner."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent
DATA_DIR = PROJECT_ROOT / "data"
THUMB_CACHE_DIR = DATA_DIR / "thumbs"
DEFAULT_DB_PATH = DATA_DIR / "catalog.db"
SETTINGS_PATH = DATA_DIR / "settings.json"
QUARANTINE_DIR_NAME = "_SMART_CLEANER_QUARANTINE"
DEFAULT_UI_PORT = 42817

SYSTEM_EXCLUDED_DIRS = frozenset({
    "$recycle.bin",
    "system volume information",
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "recovery",
    "msocache",
    "perflogs",
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    QUARANTINE_DIR_NAME.lower(),
})

VIDEO_EXTENSIONS = frozenset({
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm",
    ".m4v", ".mpg", ".mpeg", ".3gp", ".ts", ".mts", ".m2ts", ".vob",
})

IMAGE_EXTENSIONS = frozenset({
    ".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp",
    ".heic", ".heif", ".avif", ".tga", ".ppm",
})

RAW_IMAGE_EXTENSIONS = frozenset({
    ".dng", ".cr2", ".cr3", ".nef", ".arw", ".raf", ".orf", ".rw2",
})

ARCHIVE_EXTENSIONS = frozenset({
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".tgz",
})

INSTALLER_EXTENSIONS = frozenset({
    ".apk", ".xapk", ".apks", ".exe", ".msi", ".iso", ".dmg", ".deb", ".cab",
})

JUNK_FILENAMES = frozenset({
    "thumbs.db", "desktop.ini", ".ds_store", "ehthumbs.db",
})

JUNK_EXTENSIONS = frozenset({
    ".tmp", ".bak", ".dmp", ".chk",
})

DOCUMENT_EXTENSIONS = frozenset({
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".md", ".csv",
})

AUDIO_EXTENSIONS = frozenset({
    ".mp3", ".flac", ".wav", ".aac", ".ogg", ".opus", ".m4a", ".wma",
})

CLUTTER_PATH_TOKENS = (
    "downloads", "temp", "tmp", "software", "installers", "installer",
    "apps", "apk", "telegram", "whatsapp", "new folder", "desktop", "cache",
)

PROTECTED_PATH_TOKENS = (
    "family", "photos", "pictures", "memories", "documents",
    "projects", "work", "originals", "camera", "dcim", "raw",
)

CAMERA_PREFIXES = ("img_", "vid_", "dsc_", "pxl_", "dji_", "mvimg_", "gopr")


@dataclass
class CleanerSettings:
    """Persistent user configuration for safety limits, paths, and media encoding."""

    protected_paths: list[str] = field(default_factory=list)
    priority_keep_paths: list[str] = field(default_factory=list)
    whitelisted_paths: list[str] = field(default_factory=list)
    whitelisted_hashes: list[str] = field(default_factory=list)
    whitelisted_similar_keys: list[str] = field(default_factory=list)
    hide_system_libraries: bool = True
    staging_dir: str = ""
    safety_mode: str = "rolling"  # "rolling" | "strict" | "quarantine"
    quarantine_buffer_gb: float = 5.0
    min_duplicate_bytes: int = 1024  # 1 KB default

    # Performance & parallelism options (check when no heavy workload is running)
    multithread_hashing: bool = False
    hash_threads: int = 4
    parallel_physical_disks: bool = False
    debug_logs: bool = True

    # Video encoder defaults (modern PC + Android)
    video_encoder: str = "av1_nvenc"  # "av1_nvenc" | "hevc_nvenc" | "libsvtav1" | "libx265"
    video_profile: str = "near_original"  # "near_original" | "space_saver"
    video_container: str = "mp4"  # "mp4" | "mkv"
    video_min_savings_pct: float = 20.0
    video_verify_vmaf: bool = False
    video_min_vmaf: float = 92.0

    # Image encoder defaults (fast lib + smooth loading)
    image_photo_format: str = "heic"  # "heic" | "avif" | "webp" | "jpeg"
    image_graphic_format: str = "webp"  # "webp" | "avif" | "heic"
    image_profile: str = "near_original"  # "near_original" | "space_saver"
    image_min_savings_pct: float = 20.0
    image_min_saved_bytes: int = 100 * 1024
    image_min_ssim: float = 0.94

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def load(cls, path: Path = SETTINGS_PATH) -> "CleanerSettings":
        if not path.exists():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            valid_keys = {f.name for f in cls.__dataclass_fields__.values()}
            filtered = {k: v for k, v in raw.items() if k in valid_keys}
            return cls(**filtered)
        except Exception:
            return cls()

    def save(self, path: Path = SETTINGS_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
