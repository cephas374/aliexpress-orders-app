"""Search purchased AliExpress items by a physical photo vs local order pictures."""
from __future__ import annotations

import io
import threading
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from PIL import Image

from config import MEDIA_ROOT, ORDER_IMAGES_DIR
from db import connect, ensure_schema

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
_CLIP_MODEL_NAME = "clip-ViT-B-32"

_heif_registered = False
_clip_model = None
_clip_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ensure_heif() -> bool:
    global _heif_registered
    if _heif_registered:
        return True
    try:
        from pillow_heif import register_heif_opener

        register_heif_opener()
        _heif_registered = True
        return True
    except ImportError:
        return False


def _looks_like_heic(data: bytes | None = None, path: Path | None = None) -> bool:
    name = (path.name if path else "").lower()
    if name.endswith((".heic", ".heif", ".hif")):
        return True
    if data and len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12].lower()
        return brand in {
            b"heic", b"heix", b"heif", b"mif1", b"msf1", b"heim", b"heis", b"hevc",
        }
    return False


def _heif_to_pil(source):
    from pillow_heif import open_heif

    hf = open_heif(source)
    if hasattr(hf, "to_pillow"):
        return hf.to_pillow()
    return Image.frombytes(hf.mode, hf.size, hf.data, "raw")


def _open_pil(data: bytes | None = None, path: Path | None = None) -> Image.Image:
    from PIL import ImageOps

    _ensure_heif()
    last_err: Exception | None = None
    try:
        if data is not None:
            img = Image.open(io.BytesIO(data))
        else:
            img = Image.open(path)
        img = ImageOps.exif_transpose(img)
        return img.convert("RGB")
    except Exception as e:
        last_err = e
    if data is not None or path is not None:
        try:
            src = io.BytesIO(data) if data is not None else path
            img = _heif_to_pil(src)
            img = ImageOps.exif_transpose(img)
            return img.convert("RGB")
        except Exception as e:
            last_err = e
    hint = ""
    if _looks_like_heic(data, path):
        hint = " HEIC needs pillow-heif (pip install pillow-heif) and an app restart."
    raise RuntimeError(f"Could not read image.{hint} ({last_err})") from last_err


def _to_jpeg_image(pil_img: Image.Image) -> Image.Image:
    buf = io.BytesIO()
    pil_img.convert("RGB").save(buf, format="JPEG", quality=92, optimize=True)
    return Image.open(io.BytesIO(buf.getvalue())).convert("RGB")


def _clip():
    global _clip_model
    if _clip_model is not None:
        return _clip_model
    with _clip_lock:
        if _clip_model is None:
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError as e:
                raise RuntimeError(
                    "CLIP search needs sentence-transformers. "
                    "Run: pip install sentence-transformers"
                ) from e
            _clip_model = SentenceTransformer(_CLIP_MODEL_NAME)
        return _clip_model


def embed(img: Image.Image) -> np.ndarray:
    """L2-normalized CLIP vector (same as q @ vec ranking)."""
    v = _clip().encode(img.convert("RGB"))
    v = np.asarray(v, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(v))
    if n > 0:
        v = v / n
    return v


def _resolve_existing_file(raw: str | None) -> Path | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    candidates = [Path(s)]
    if not Path(s).is_absolute():
        candidates.append(MEDIA_ROOT / s)
        candidates.append(MEDIA_ROOT / s.lstrip("/\\"))
        candidates.append(ORDER_IMAGES_DIR / s)
    for p in candidates:
        try:
            if p.is_file() and p.stat().st_size > 0 and p.suffix.lower() in _IMAGE_EXTS:
                return p.resolve()
        except OSError:
            continue
    return None


def _item_image_files(row: dict) -> list[Path]:
    seen: set[str] = set()
    out: list[Path] = []
    for key in ("local_image_path", "local_image_by_order_path"):
        p = _resolve_existing_file(row.get(key))
        if p is None:
            continue
        k = str(p)
        if k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out


def _ensure_item_vectors(conn, item_id: int, files: list[Path]) -> list[dict]:
    if not files:
        return []
    cached = {
        r["path"]: dict(r)
        for r in conn.execute(
            """
            SELECT path, mtime, size, clip_blob
            FROM order_image_phash WHERE item_id=?
            """,
            (int(item_id),),
        ).fetchall()
    }
    out: list[dict] = []
    now = _now()
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue
        key = str(p)
        prev = cached.get(key)
        blob = prev.get("clip_blob") if prev else None
        fresh = (
            prev
            and blob
            and abs(float(prev.get("mtime") or 0) - st.st_mtime) < 0.01
            and int(prev.get("size") or 0) == int(st.st_size)
        )
        if fresh:
            vec = np.frombuffer(blob, dtype=np.float32).copy()
            n = float(np.linalg.norm(vec))
            if n > 0:
                vec = vec / n
            out.append({"item_id": int(item_id), "path": key, "vec": vec})
            continue
        try:
            vec = embed(_to_jpeg_image(_open_pil(path=p)))
        except Exception:
            continue
        conn.execute(
            """
            INSERT INTO order_image_phash(item_id, path, mtime, size, clip_blob, updated_at)
            VALUES (?,?,?,?,?,?)
            ON CONFLICT(item_id, path) DO UPDATE SET
                mtime=excluded.mtime,
                size=excluded.size,
                clip_blob=excluded.clip_blob,
                updated_at=excluded.updated_at
            """,
            (int(item_id), key, st.st_mtime, int(st.st_size), vec.astype(np.float32).tobytes(), now),
        )
        out.append({"item_id": int(item_id), "path": key, "vec": vec})
    return out


def search_purchased_items_by_image(
    image_bytes: bytes,
    *,
    limit: int = 24,
    min_score: float = 0.22,
) -> dict:
    """Both camera and upload use the configured AI vision model to find similar order photos."""
    from chatgpt_photo import search_with_chatgpt

    return search_with_chatgpt(image_bytes, limit=limit)
    if not image_bytes:
        return {"ok": False, "error": "No image data", "matches": [], "indexed": 0}

    try:
        q = embed(_to_jpeg_image(_open_pil(data=image_bytes)))
    except Exception as e:
        return {
            "ok": False,
            "error": f"Could not read image: {e}",
            "matches": [],
            "indexed": 0,
        }

    conn = connect()
    ensure_schema(conn)
    rows = [
        dict(r)
        for r in conn.execute(
            """
            SELECT id, order_id, title, display_name, order_title, group_key, category,
                   local_image_path, local_image_by_order_path, image_url, product_url,
                   unit_price, line_total
            FROM items
            """
        ).fetchall()
    ]

    gallery: list[tuple[int, dict, str, np.ndarray]] = []
    indexed_ids: set[int] = set()
    for row in rows:
        try:
            iid = int(row["id"])
        except (TypeError, ValueError):
            continue
        files = _item_image_files(row)
        for feat in _ensure_item_vectors(conn, iid, files):
            indexed_ids.add(iid)
            gallery.append((len(gallery), row, feat["path"], feat["vec"]))

    conn.commit()
    conn.close()

    ranked = sorted(
        (
            (i, row, path, float(q @ vec))
            for i, row, path, vec in gallery
        ),
        key=lambda x: x[3],
        reverse=True,
    )

    best: dict[int, dict] = {}
    for _i, row, path, score in ranked:
        iid = int(row["id"])
        if iid in best:
            continue
        best[iid] = {
            "item_id": iid,
            "score": round(score, 4),
            "percent": int(round(max(0.0, min(1.0, score)) * 100)),
            "path": path,
            "order_id": row.get("order_id"),
            "title": row.get("display_name")
            or row.get("title")
            or row.get("order_title")
            or f"Item {iid}",
            "group_key": row.get("group_key") or "",
            "category": row.get("category") or "",
            "unit_price": row.get("unit_price"),
            "line_total": row.get("line_total"),
            "product_url": row.get("product_url") or "",
            "image_url": f"/api/image/{iid}",
        }

    kept = [m for m in best.values() if m["score"] >= min_score]
    if not kept:
        kept = list(best.values())[: min(8, limit)]
    kept = kept[: max(1, min(int(limit or 24), 50))]

    return {
        "ok": True,
        "method": "clip-ViT-B-32",
        "matches": kept,
        "count": len(kept),
        "purchased_items": len(rows),
        "indexed_with_photos": len(indexed_ids),
        "message": (
            f"{len(kept)} CLIP match(es) from {len(indexed_ids)} purchased item(s) with photos"
            if indexed_ids
            else "No local photos found. Use Refresh images first."
        ),
    }
