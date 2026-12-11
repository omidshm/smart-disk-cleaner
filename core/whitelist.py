"""System/SDK/compiler library detection and persistent whitelist matching."""

from __future__ import annotations

from pathlib import Path

from config import CleanerSettings

SYSTEM_LIB_EXTENSIONS = frozenset({
    ".a", ".so", ".lib", ".o", ".obj", ".pdb", ".dll", ".sys", ".drv", ".ocx",
    ".ax", ".tlb", ".h", ".hpp", ".hxx", ".inl", ".mod", ".pyc", ".pyo",
    ".pyd", ".class", ".rlib", ".d", ".def", ".exp", ".ilk", ".la",
})

SYSTEM_SDK_PATH_TOKENS = (
    "android-ndk",
    "android_ndk",
    "android-sdk",
    "\\sysroot\\",
    "/sysroot/",
    "\\toolchains\\",
    "/toolchains/",
    "\\platforms\\android-",
    "/platforms/android-",
    "\\usr\\lib",
    "/usr/lib",
    "\\usr\\include",
    "/usr/include",
    "\\site-packages\\",
    "\\dist-packages\\",
    "\\.cargo\\",
    "\\.rustup\\",
    "\\.gradle\\",
    "\\.nuget\\",
    "\\vcpkg\\",
    "\\mingw",
    "\\cygwin",
    "\\llvm\\",
    "\\clang\\",
    "\\winsxs\\",
    "\\anaconda",
    "\\steamapps\\",
    "\\epic games\\",
)

SDK_ROOT_MARKERS = (
    "android-ndk",
    "android_ndk",
    "android-sdk",
    "toolchains",
    "vcpkg",
    "mingw",
    "cygwin",
    "anaconda",
    "steamapps",
)


def is_system_or_library_file(full_path: str, ext: str = "") -> bool:
    """Return True if file looks like a compiler, SDK/NDK, or system library artifact."""
    low_ext = (ext or Path(full_path).suffix).lower()
    if low_ext in SYSTEM_LIB_EXTENSIONS:
        return True
    norm = full_path.lower().replace("/", "\\")
    return any(tok.replace("/", "\\") in norm for tok in SYSTEM_SDK_PATH_TOKENS)


def is_whitelisted_path(full_path: str, rel_path: str, settings: CleanerSettings) -> bool:
    """Return True if full_path or rel_path falls inside any protected or whitelisted folder."""
    norm_full = full_path.lower().replace("/", "\\").rstrip("\\")
    norm_rel = rel_path.lower().replace("/", "\\").rstrip("\\")
    for raw in list(settings.protected_paths) + list(settings.whitelisted_paths):
        p = str(raw or "").strip().lower().replace("/", "\\").rstrip("\\")
        if not p:
            continue
        if norm_full == p or norm_full.startswith(p + "\\"):
            return True
        if norm_rel == p or norm_rel.startswith(p + "\\"):
            return True
    return False


def detect_smart_whitelist_folder(full_path: str) -> str:
    """Suggest the nearest SDK/NDK root folder if present, otherwise the file's parent folder."""
    p = Path(full_path)
    parts = p.parts
    for idx, part in enumerate(parts):
        low = part.lower()
        if any(m in low for m in SDK_ROOT_MARKERS):
            # If the next segment is the exact same NDK folder nested (e.g. wrapper\android-ndk-r20b), include up to idx
            return str(Path(*parts[: idx + 1]))
    return str(p.parent)
