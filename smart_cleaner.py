"""CLI & Local Web Dashboard launcher for Smart Disk Cleaner."""

from __future__ import annotations

import argparse
import sys
import webbrowser

from config import DEFAULT_DB_PATH, DEFAULT_UI_PORT, CleanerSettings
from core.catalog import CatalogDB
from core.duplicates import query_duplicate_groups
from core.image_analyzer import query_image_candidates
from core.image_encoder import compress_single_image
from core.logger import setup_logging
from core.power import run_full_scan_pipeline, schedule_windows_shutdown
from core.similarity import find_similar_version_groups
from core.trash_ranker import query_trash_candidates
from core.video_analyzer import query_video_candidates
from core.video_encoder import encode_single_video
from ui.server import start_ui_server


def _fmt_bytes(num: int) -> str:
    val = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(val) < 1024.0:
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} PB"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Smart Disk Cleaner, Image & Video Optimizer")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="Path to central SQLite catalog")
    sub = parser.add_subparsers(dest="cmd")

    p_ui = sub.add_parser("ui", help="Start local web dashboard")
    p_ui.add_argument("--port", type=int, default=DEFAULT_UI_PORT)
    p_ui.add_argument("--no-browser", action="store_true")

    p_scan = sub.add_parser("scan", help="Scan one or more disks/folders sequentially into the catalog")
    p_scan.add_argument("targets", nargs="+", help="One or more drives or folders, e.g. D:\\ E:\\ F:\\")
    p_scan.add_argument("--no-cross-drive", action="store_true")
    p_scan.add_argument("--no-media-probe", action="store_true")
    p_scan.add_argument("--shutdown", action="store_true", help="Shut down PC after all queued scans complete")
    p_scan.add_argument("--shutdown-delay", type=int, default=60, help="Seconds before shutdown (default: 60)")

    p_dupes = sub.add_parser("dupes", help="List exact duplicate groups")
    p_dupes.add_argument("--volume", default=None)
    p_dupes.add_argument("--no-cross-drive", action="store_true")
    p_dupes.add_argument("--limit", type=int, default=20)

    p_sim = sub.add_parser("similar", help="List version / name-similarity groups")
    p_sim.add_argument("--volume", default=None)
    p_sim.add_argument("--limit", type=int, default=20)

    p_trash = sub.add_parser("trash", help="List ranked likely-trash items")
    p_trash.add_argument("--volume", default=None)
    p_trash.add_argument("--min-score", type=int, default=40)
    p_trash.add_argument("--limit", type=int, default=30)

    p_evid = sub.add_parser("encode-videos", help="Encode bloated videos 1-by-1")
    p_evid.add_argument("--volume", default=None)
    p_evid.add_argument("--encoder", default=None, choices=["av1_nvenc", "hevc_nvenc", "libsvtav1", "libx265"])
    p_evid.add_argument("--profile", default=None, choices=["near_original", "space_saver"])
    p_evid.add_argument("--container", default=None, choices=["mp4", "mkv"])
    p_evid.add_argument("--limit", type=int, default=10)

    p_eimg = sub.add_parser("encode-images", help="Compress bloated images 1-by-1")
    p_eimg.add_argument("--volume", default=None)
    p_eimg.add_argument("--format", default=None, choices=["auto", "heic", "avif", "webp", "jpeg"])
    p_eimg.add_argument("--profile", default=None, choices=["near_original", "space_saver"])
    p_eimg.add_argument("--limit", type=int, default=25)

    args = parser.parse_args(argv)
    if not args.cmd:
        args.cmd = "ui"
        args.port = DEFAULT_UI_PORT
        args.no_browser = False

    db = CatalogDB(args.db)
    settings = CleanerSettings.load()
    setup_logging(settings.debug_logs)

    if args.cmd == "ui":
        server = start_ui_server(port=args.port, db_path=db.db_path)
        bound_port = server.server_address[1]
        url = f"http://127.0.0.1:{bound_port}"
        print(f"Smart Disk Cleaner Dashboard running at {url}")
        print("Live debug logs will appear below. Press Ctrl+C to stop.")
        if not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down...")
            server.shutdown()
        return 0

    if args.cmd == "scan":
        total_targets = len(args.targets)
        for idx, target in enumerate(args.targets, start=1):
            print(f"[{idx}/{total_targets}] Scanning {target} ...")
            res = run_full_scan_pipeline(
                target,
                db,
                settings,
                cross_drive=not args.no_cross_drive,
                probe_media=not args.no_media_probe,
            )
            print(
                f"  -> [{res['label']} {res['volume_id']}] {res['files_scanned']} files "
                f"({_fmt_bytes(res['total_bytes'])}) | "
                f"hashes: {res['partial_hashed']} partial, {res['full_hashed']} full | "
                f"trash scored: {res['trash_scored']}"
            )
            if not args.no_media_probe:
                print(
                    f"     images: {res['images']['candidates']}/{res['images']['inspected']} bloated | "
                    f"videos: {res['videos']['candidates']}/{res['videos']['probed']} bloated"
                )
        if args.shutdown:
            db.checkpoint()
            ok, msg = schedule_windows_shutdown(delay_seconds=args.shutdown_delay)
            print(msg)
            if not ok:
                return 1
        return 0

    if args.cmd == "dupes":
        res = query_duplicate_groups(db, settings, volume_id=args.volume, cross_drive=not args.no_cross_drive, limit=args.limit)
        print(f"Exact duplicate groups: {res['total_groups']} | Wasted: {_fmt_bytes(res['total_wasted_bytes'])}")
        for g in res["groups"]:
            print(f"\n[{_fmt_bytes(g['file_size'])} x {g['count']} | save {_fmt_bytes(g['wasted_bytes'])}]")
            for it in g["items"]:
                status = "KEEP" if it["recommended_action"] == "keep" else "DUPE"
                on_tag = "online" if it["is_online"] else "OFFLINE"
                print(f"  [{status}] ({it['volume_label']} {on_tag}) {it['full_path']}")
        return 0

    if args.cmd == "similar":
        res = find_similar_version_groups(db, volume_id=args.volume, limit=args.limit)
        print(f"Similar/Version groups: {res['total_groups']} | Reclaimable: {_fmt_bytes(res['total_reclaimable_bytes'])}")
        for g in res["groups"]:
            print(f"\nFamily: {g['family_name']}{g['ext']} [{g['variant'] or 'default'}] (save {_fmt_bytes(g['reclaimable_bytes'])})")
            for it in g["items"]:
                tag = "KEEP" if it["recommended_action"] == "keep_newest" else "OLD "
                print(f"  [{tag}] v={it['version_str'] or '?'} {_fmt_bytes(it['size'])} | {it['full_path']}")
        return 0

    if args.cmd == "trash":
        res = query_trash_candidates(db, volume_id=args.volume, min_score=args.min_score, limit=args.limit)
        print(f"Trash candidates (score >= {args.min_score}): {res['total_items']} | {_fmt_bytes(res['total_bytes'])}")
        for it in res["items"]:
            print(f"  [Score {it['trash_score']:3d}] {_fmt_bytes(it['size']):>9s} | {it['full_path']} :: {', '.join(it['reasons'])}")
        return 0

    if args.cmd == "encode-videos":
        res = query_video_candidates(db, volume_id=args.volume, limit=args.limit)
        print(f"Encoding top {len(res['items'])} of {res['total_items']} bloated videos (est save {_fmt_bytes(res['total_est_saved_bytes'])})")
        for it in res["items"]:
            out = encode_single_video(
                it["id"], db, settings,
                encoder_override=args.encoder, profile_override=args.profile, container_override=args.container,
            )
            print(f"  -> {it['filename']}: {out.get('status')} (saved {_fmt_bytes(out.get('bytes_saved', 0))})")
        return 0

    if args.cmd == "encode-images":
        res = query_image_candidates(db, volume_id=args.volume, limit=args.limit)
        print(f"Compressing top {len(res['items'])} of {res['total_items']} bloated images (est save {_fmt_bytes(res['total_est_saved_bytes'])})")
        for it in res["items"]:
            out = compress_single_image(
                it["id"], db, settings,
                format_override=args.format, profile_override=args.profile,
            )
            print(f"  -> {it['filename']}: {out.get('status')} (saved {_fmt_bytes(out.get('bytes_saved', 0))})")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
