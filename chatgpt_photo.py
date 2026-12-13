"""Find similar order photos with the user's ChatGPT (openai-codex) login.

Catalog pictures are described in the background. A camera or upload photo is
described the same way, then ChatGPT ranks the stored descriptions.
"""
from __future__ import annotations

import base64
import io
import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from PIL import Image

from db import connect, ensure_schema

# Credentials are configured during initial setup (python configure.py) and kept
# in the git-ignored .env file. Two options:
#   OPENAI_API_KEY                 - an OpenAI API key (uses the OpenAI API)
#   ALIEXPRESS_CHATGPT_AUTH_FILE   - a JSON auth file holding a ChatGPT/Codex
#                                    access token (optional; advanced users)
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
AUTH_FILE = os.environ.get("ALIEXPRESS_CHATGPT_AUTH_FILE", "").strip()
OPENAI_URL = os.environ.get("OPENAI_RESPONSES_URL", "https://api.openai.com/v1/responses").strip()
CODEX_URL = "https://chatgpt.com/backend-api/codex/responses"
MODEL = os.environ.get("ALIEXPRESS_PHOTO_MODEL", "gpt-5.6-luna").strip()
_index_lock = threading.Lock()
_index_started = False


def _auth_file_token() -> str:
    if not AUTH_FILE:
        return ""
    path = Path(AUTH_FILE).expanduser()
    if not path.is_file():
        return ""
    data = json.loads(path.read_text(encoding="utf-8"))
    pool = (data.get("credential_pool") or {}).get("openai-codex") or []
    for entry in pool:
        token = (entry.get("access_token") or "").strip()
        if token and entry.get("last_status") != "disabled":
            return token
    token = (
        ((data.get("providers") or {}).get("openai-codex") or {}).get("tokens") or {}
    ).get("access_token") or data.get("access_token") or ""
    return str(token).strip()


def is_configured() -> bool:
    """True when photo search has credentials to call the model."""
    try:
        return bool(OPENAI_API_KEY or _auth_file_token())
    except Exception:
        return False


def _endpoint() -> tuple[str, dict[str, str]]:
    headers = {"Content-Type": "application/json"}
    if OPENAI_API_KEY:
        headers["Authorization"] = f"Bearer {OPENAI_API_KEY}"
        return OPENAI_URL, headers
    token = _auth_file_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
        return CODEX_URL, headers
    raise RuntimeError(
        "Photo search is not configured. Run python configure.py and add an "
        "OpenAI API key (OPENAI_API_KEY)."
    )


def _jpeg_b64(data: bytes | None = None, path: Path | None = None) -> str:
    if data is not None:
        img = Image.open(io.BytesIO(data))
    elif path is not None:
        img = Image.open(path)
    else:
        raise RuntimeError("no image")
    img = img.convert("RGB")
    img.thumbnail((512, 512))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=70)
    return base64.b64encode(buf.getvalue()).decode()


def _parse_stream(raw: str) -> str:
    parts: list[str] = []
    for block in raw.split("\n\n"):
        payload = "".join(
            line[5:].strip() for line in block.splitlines() if line.startswith("data:")
        )
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        kind = event.get("type")
        if kind == "error":
            err = event.get("error") or {}
            raise RuntimeError(err.get("message") or "ChatGPT error")
        if kind == "response.output_text.delta":
            parts.append(event.get("delta") or "")
        elif kind == "response.completed" and not parts:
            for item in (event.get("response") or {}).get("output") or []:
                for content in item.get("content") or []:
                    if content.get("text"):
                        parts.append(content["text"])
    text = "".join(parts).strip()
    if not text:
        raise RuntimeError("ChatGPT returned no text")
    return text


def ask(prompt: str, image: bytes | None = None, path: Path | None = None) -> str:
    content: list[dict] = [{"type": "input_text", "text": prompt}]
    if image is not None or path is not None:
        content.append(
            {
                "type": "input_image",
                "image_url": "data:image/jpeg;base64," + _jpeg_b64(image, path),
            }
        )
    body = {
        "model": MODEL,
        "store": False,
        "stream": True,
        "input": [{"role": "user", "content": content}],
    }
    url, headers = _endpoint()
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            return _parse_stream(resp.read().decode())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise RuntimeError(f"ChatGPT HTTP {exc.code}: {detail}") from exc


def ensure_ai_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS image_ai (
            image_id INTEGER PRIMARY KEY,
            description TEXT NOT NULL,
            model TEXT,
            updated_at TEXT
        )
        """
    )


def _catalog() -> list[dict]:
    conn = connect()
    ensure_schema(conn)
    ensure_ai_table(conn)
    rows = conn.execute(
        """
        SELECT i.image_id, img.canonical_path
        FROM items i
        JOIN images img ON img.id = i.image_id
        WHERE i.image_id IS NOT NULL
          AND img.canonical_path IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM image_ai a WHERE a.image_id = i.image_id)
        GROUP BY i.image_id
        """
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def index_one(image_id: int, path: str) -> None:
    text = ask(
        "Describe this product photo for visual search. "
        "Reply with one line: object, color, shape, pattern, and any readable text. No extra words.",
        path=Path(path),
    )
    conn = connect()
    ensure_ai_table(conn)
    conn.execute(
        """
        INSERT INTO image_ai(image_id, description, model, updated_at)
        VALUES (?,?,?,datetime('now'))
        ON CONFLICT(image_id) DO UPDATE SET
            description=excluded.description,
            model=excluded.model,
            updated_at=excluded.updated_at
        """,
        (image_id, text[:400], MODEL),
    )
    conn.commit()
    conn.close()


def index_pending(limit: int = 8) -> int:
    done = 0
    for row in _catalog()[:limit]:
        path = row.get("canonical_path")
        if not path or not Path(path).is_file():
            continue
        try:
            index_one(int(row["image_id"]), path)
            done += 1
        except Exception:
            time.sleep(2)
            break
        time.sleep(1.2)
    return done


def start_background_index() -> None:
    global _index_started
    with _index_lock:
        if _index_started:
            return
        _index_started = True

    if not is_configured():
        return

    def loop() -> None:
        while True:
            try:
                n = index_pending(6)
            except Exception:
                n = 0
            time.sleep(8 if n else 30)

    threading.Thread(target=loop, name="chatgpt-photo-index", daemon=True).start()


def _rank(query: str, rows: list[dict]) -> list[tuple[int, float]]:
    scored: list[tuple[int, float]] = []
    for start in range(0, len(rows), 40):
        batch = rows[start : start + 40]
        lines = "\n".join(f"{r['image_id']}: {r['description']}" for r in batch)
        raw = ask(
            "The shopper photo is: "
            + query
            + "\nWhich catalog photos are the same kind of object? "
            "Reply with JSON only: [{\"image_id\":1,\"score\":0.0}] "
            "Scores are 0 to 1. Include only scores at or above 0.35.\n"
            + lines
        )
        start_json = raw.find("[")
        end_json = raw.rfind("]")
        if start_json < 0 or end_json < start_json:
            continue
        try:
            parsed = json.loads(raw[start_json : end_json + 1])
        except json.JSONDecodeError:
            continue
        for item in parsed:
            try:
                scored.append((int(item["image_id"]), float(item["score"])))
            except (KeyError, TypeError, ValueError):
                continue
    best: dict[int, float] = {}
    for image_id, score in scored:
        best[image_id] = max(score, best.get(image_id, 0))
    return sorted(best.items(), key=lambda pair: pair[1], reverse=True)


def search_with_chatgpt(image_bytes: bytes, *, limit: int = 24) -> dict:
    start_background_index()
    conn = connect()
    ensure_schema(conn)
    ensure_ai_table(conn)
    indexed = conn.execute("SELECT COUNT(*) c FROM image_ai").fetchone()["c"]
    total = conn.execute(
        "SELECT COUNT(DISTINCT image_id) c FROM items WHERE image_id IS NOT NULL"
    ).fetchone()["c"]
    if indexed < 8:
        conn.close()
        return {
            "ok": True,
            "method": "chatgpt",
            "matches": [],
            "indexed_with_photos": indexed,
            "purchased_items": total,
            "message": f"ChatGPT is describing order photos in the background ({indexed} of {total}). Try the photo again in a few minutes.",
        }
    try:
        query = ask(
            "Describe this shopper photo for matching purchased products. "
            "One line: object, color, shape, pattern, readable text.",
            image=image_bytes,
        )
    except Exception as exc:
        conn.close()
        return {"ok": False, "error": str(exc), "matches": [], "indexed": indexed}
    captions = [
        dict(r)
        for r in conn.execute("SELECT image_id, description FROM image_ai").fetchall()
    ]
    ranked = _rank(query, captions)
    if not ranked:
        conn.close()
        return {
            "ok": True,
            "method": "chatgpt",
            "matches": [],
            "indexed_with_photos": indexed,
            "message": "ChatGPT did not find a similar purchased photo.",
        }
    matches = []
    for image_id, score in ranked[: max(1, min(limit, 24))]:
        row = conn.execute(
            """
            SELECT id, order_id, title, display_name, order_title, group_key, category,
                   unit_price, line_total, product_url, image_id,
                   (SELECT COUNT(DISTINCT order_id) FROM items x WHERE x.image_id=items.image_id) AS order_count
            FROM items
            WHERE image_id=?
            ORDER BY id
            LIMIT 1
            """,
            (image_id,),
        ).fetchone()
        if not row:
            continue
        item_id = int(row["id"])
        matches.append(
            {
                "item_id": item_id,
                "score": round(score, 4),
                "percent": int(round(max(0.0, min(1.0, score)) * 100)),
                "order_id": row["order_id"],
                "title": row["display_name"] or row["title"] or row["order_title"] or f"Item {item_id}",
                "group_key": f"img:{int(row['image_id'])}" if row["image_id"] else (row["group_key"] or ""),
                "image_id": row["image_id"],
                "order_count": row["order_count"] or 1,
                "category": row["category"] or "",
                "unit_price": row["unit_price"],
                "line_total": row["line_total"],
                "product_url": row["product_url"] or "",
                "image_url": f"/api/image/{item_id}",
            }
        )
    conn.close()
    return {
        "ok": True,
        "method": "chatgpt",
        "matches": matches,
        "count": len(matches),
        "indexed_with_photos": indexed,
        "message": f"ChatGPT compared this photo with {indexed} described order photos.",
    }
