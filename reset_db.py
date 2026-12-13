"""
Wipe app SQLite — ONE TIME only when you want a clean start.

Does NOT delete pictures under F:\\PROJECT STUFF\\ALIEXPRESS
(unless you pass --also-images).

Normal scrapes should use:  py -3.12 scrape_orders.py
"""
from __future__ import annotations

import argparse
import shutil
from pathlib import Path

from config import DB_PATH, ORDER_IMAGES_DIR, ensure_data_dir, ensure_media_dirs
from db import connect, ensure_schema


def main() -> None:
    ap = argparse.ArgumentParser(description="One-time wipe of app SQLite")
    ap.add_argument(
        "--also-images",
        action="store_true",
        help="Also delete F:\\PROJECT STUFF\\ALIEXPRESS\\images\\orders (careful)",
    )
    ap.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    args = ap.parse_args()

    if not args.yes:
        print("This wipes the app database ONCE.")
        print(f"  DB: {DB_PATH}")
        if args.also_images:
            print(f"  Images: {ORDER_IMAGES_DIR}")
        ans = input("Type YES to continue: ").strip()
        if ans != "YES":
            print("Cancelled.")
            return

    ensure_data_dir()
    for p in (DB_PATH, Path(str(DB_PATH) + "-wal"), Path(str(DB_PATH) + "-shm")):
        if p.exists():
            p.unlink()
            print(f"Deleted {p}")
    conn = connect()
    ensure_schema(conn)
    conn.close()
    print(f"Empty DB ready: {DB_PATH}")

    if args.also_images:
        ensure_media_dirs()
        if ORDER_IMAGES_DIR.exists():
            shutil.rmtree(ORDER_IMAGES_DIR)
            ORDER_IMAGES_DIR.mkdir(parents=True, exist_ok=True)
            print(f"Cleared images: {ORDER_IMAGES_DIR}")

    print()
    print("Next scrapes keep this data (no auto-wipe):")
    print("  py -3.12 scrape_orders.py")
    print("  or: scrape_orders.bat")


if __name__ == "__main__":
    main()
