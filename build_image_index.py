"""Build the image index. One row per distinct picture; extra files only link to it.

Compares decoded images with a 64-bit difference hash. A distance of 0 means the
same picture (jpg and webp of one item, or the same file saved under many orders).
Exact file hashes are checked first so identical bytes are never opened twice.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageOps

import os

from config import IMAGES_DIR, resolve_path
from db import connect, ensure_schema

# Optional extra folder of older pictures to index (e.g. ./archive/images).
_archive = os.environ.get("ALIEXPRESS_ARCHIVE_IMAGES_DIR", "").strip()
ARCHIVE = resolve_path(_archive, Path(__file__).resolve().parent / "archive" / "images")
LIVE = IMAGES_DIR
EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}


def log(msg: str) -> None:
    print(msg, flush=True)


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def dhash(path: Path, size: int = 8) -> tuple[str, int, int]:
    img = ImageOps.exif_transpose(Image.open(path))
    width, height = img.size
    gray = img.convert("L").resize((size + 1, size), Image.Resampling.BOX)
    px = gray.tobytes()
    w = size + 1
    bits = 0
    for y in range(size):
        row = y * w
        for x in range(size):
            bits = (bits << 1) | (1 if px[row + x] > px[row + x + 1] else 0)
    return f"{bits:016x}", width, height


def order_id_of(path: Path) -> str | None:
    parts = path.parts
    if "orders" in parts:
        i = parts.index("orders")
        if i + 1 < len(parts):
            return parts[i + 1]
    return None


def index_roots(conn, roots: list[Path]) -> None:
    files = []
    for root in roots:
        if not root.is_dir():
            continue
        files.extend(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in EXTS)
    files.sort()
    log(f"Scanning {len(files)} image files")

    by_sha = {
        row["file_sha256"]: row["image_id"]
        for row in conn.execute(
            "SELECT file_sha256, image_id FROM image_files WHERE file_sha256 IS NOT NULL"
        )
    }
    by_dhash = {
        row["dhash"]: row["id"]
        for row in conn.execute("SELECT id, dhash FROM images")
    }
    known_paths = {row["path"] for row in conn.execute("SELECT path FROM image_files")}

    added = linked_file = linked_image = unreadable = 0
    now = datetime.now(timezone.utc).isoformat()
    for n, path in enumerate(files, start=1):
        spath = str(path)
        if spath in known_paths:
            continue
        try:
            sha = file_sha256(path)
        except OSError as e:
            log(f"skip {path.name}: {e}")
            unreadable += 1
            continue
        size = path.stat().st_size
        oid = order_id_of(path)
        if sha in by_sha:
            conn.execute(
                """
                INSERT OR IGNORE INTO image_files
                    (image_id, path, order_id, file_sha256, match_method, byte_size)
                VALUES (?, ?, ?, ?, 'exact_file', ?)
                """,
                (by_sha[sha], spath, oid, sha, size),
            )
            known_paths.add(spath)
            linked_file += 1
            continue
        try:
            digest, width, height = dhash(path)
        except Exception as e:
            log(f"unreadable {path.name}: {type(e).__name__}")
            unreadable += 1
            continue
        image_id = by_dhash.get(digest)
        if image_id is not None:
            conn.execute(
                """
                INSERT OR IGNORE INTO image_files
                    (image_id, path, order_id, file_sha256, match_method, byte_size)
                VALUES (?, ?, ?, ?, 'same_image', ?)
                """,
                (image_id, spath, oid, sha, size),
            )
            by_sha[sha] = image_id
            known_paths.add(spath)
            linked_image += 1
        else:
            cur = conn.execute(
                """
                INSERT INTO images
                    (dhash, width, height, canonical_path, file_sha256, byte_size, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (digest, width, height, spath, sha, size, now),
            )
            image_id = cur.lastrowid
            conn.execute(
                """
                INSERT INTO image_files
                    (image_id, path, order_id, file_sha256, match_method, byte_size)
                VALUES (?, ?, ?, ?, 'canonical', ?)
                """,
                (image_id, spath, oid, sha, size),
            )
            by_dhash[digest] = image_id
            by_sha[sha] = image_id
            known_paths.add(spath)
            added += 1
        if n % 500 == 0:
            conn.commit()
            log(f"  {n}/{len(files)}  unique {added}  same-image {linked_image}  exact-file {linked_file}")
    conn.commit()
    unique = conn.execute("SELECT COUNT(*) c FROM images").fetchone()["c"]
    refs = conn.execute("SELECT COUNT(*) c FROM image_files").fetchone()["c"]
    log(f"Done. files {len(files)}  unique images {unique}  file links {refs}")
    log(f"  new images {added}  linked as same picture {linked_image}  exact file copies {linked_file}  unreadable {unreadable}")


def main() -> int:
    conn = connect()
    ensure_schema(conn)
    index_roots(conn, [ARCHIVE, LIVE])
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
