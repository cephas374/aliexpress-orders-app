"""One stored picture per distinct image. Callers compare before keeping a copy."""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageOps

EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def dhash_of(path: Path, size: int = 8) -> tuple[str, int, int]:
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


def canonical_path(conn, image_id: int) -> str | None:
    row = conn.execute(
        "SELECT canonical_path FROM images WHERE id=?", (image_id,)
    ).fetchone()
    return row["canonical_path"] if row else None


def register_file(conn, path: Path, order_id: str | None = None) -> tuple[int, str, str]:
    """Return (image_id, canonical_path, match_method). Does not copy the file."""
    path = Path(path)
    spath = str(path)
    existing = conn.execute(
        """
        SELECT f.image_id, i.canonical_path
        FROM image_files f
        JOIN images i ON i.id = f.image_id
        WHERE f.path=?
        """,
        (spath,),
    ).fetchone()
    if existing:
        return existing["image_id"], existing["canonical_path"], "already"

    sha = file_sha256(path)
    by_sha = conn.execute(
        """
        SELECT f.image_id, i.canonical_path
        FROM image_files f
        JOIN images i ON i.id = f.image_id
        WHERE f.file_sha256=?
        """,
        (sha,),
    ).fetchone()
    if by_sha:
        _link(conn, by_sha["image_id"], spath, order_id or order_id_of(path), sha, path.stat().st_size, "exact_file")
        return by_sha["image_id"], by_sha["canonical_path"], "exact_file"

    digest, width, height = dhash_of(path)
    by_hash = conn.execute(
        "SELECT id, canonical_path FROM images WHERE dhash=?", (digest,)
    ).fetchone()
    size = path.stat().st_size
    oid = order_id or order_id_of(path)
    if by_hash:
        _link(conn, by_hash["id"], spath, oid, sha, size, "same_image")
        return by_hash["id"], by_hash["canonical_path"], "same_image"

    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        """
        INSERT INTO images
            (dhash, width, height, canonical_path, file_sha256, byte_size, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (digest, width, height, spath, sha, size, now),
    )
    image_id = cur.lastrowid
    _link(conn, image_id, spath, oid, sha, size, "canonical")
    return image_id, spath, "canonical"


def _link(conn, image_id, path, order_id, sha, size, method) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO image_files
            (image_id, path, order_id, file_sha256, match_method, byte_size)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (image_id, path, order_id, sha, method, size),
    )


def image_for_order_product(conn, order_id: str, product_id: str | None) -> tuple[int, str] | None:
    """Reuse an indexed picture for this order line. No new file."""
    if not order_id:
        return None
    if product_id:
        row = conn.execute(
            """
            SELECT i.id, i.canonical_path
            FROM image_files f
            JOIN images i ON i.id = f.image_id
            WHERE f.order_id=? AND f.path LIKE ?
            ORDER BY f.match_method='canonical' DESC, f.id
            LIMIT 1
            """,
            (str(order_id), f"%_{product_id}_%"),
        ).fetchone()
        if row:
            return row["id"], row["canonical_path"]
    row = conn.execute(
        """
        SELECT i.id, i.canonical_path
        FROM image_files f
        JOIN images i ON i.id = f.image_id
        WHERE f.order_id=?
        ORDER BY f.id
        LIMIT 1
        """,
        (str(order_id),),
    ).fetchone()
    if row:
        return row["id"], row["canonical_path"]
    return None


def resolve_item_file(conn, item_id: int) -> Path | None:
    row = conn.execute(
        """
        SELECT i.image_id, i.local_image_path, i.local_image_by_order_path,
               img.canonical_path
        FROM items i
        LEFT JOIN images img ON img.id = i.image_id
        WHERE i.id=?
        """,
        (item_id,),
    ).fetchone()
    if not row:
        return None
    candidates = [row["canonical_path"], row["local_image_path"], row["local_image_by_order_path"]]
    for raw in candidates:
        if not raw:
            continue
        path = Path(raw)
        if path.is_file() and path.stat().st_size > 0:
            return path
        linked = conn.execute(
            """
            SELECT i.canonical_path
            FROM image_files f
            JOIN images i ON i.id = f.image_id
            WHERE f.path=?
            """,
            (str(path),),
        ).fetchone()
        if linked:
            canon = Path(linked["canonical_path"])
            if canon.is_file() and canon.stat().st_size > 0:
                return canon
    return None
