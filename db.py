"""SQLite schema and connection helpers."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from config import DB_PATH, ensure_data_dir

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    order_date TEXT,
    status TEXT,
    store TEXT,
    order_total REAL,
    subtotal_est REAL,
    discount_est REAL,
    completeness TEXT,
    detail_url TEXT,
    tracking_url TEXT,
    shipping_address TEXT,
    payment_method TEXT,
    item_count INTEGER DEFAULT 0,
    notes TEXT,
    refund_amount_total REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL,
    item_index INTEGER,
    title TEXT,
    order_title TEXT,
    display_name TEXT,
    group_key TEXT,
    image_key TEXT,
    category TEXT,
    category_method TEXT,
    main_purpose TEXT DEFAULT 'Unknown',
    sku_attributes TEXT,
    sku_id TEXT,
    qty INTEGER,
    unit_price REAL,
    line_total REAL,
    price_paid_before_tax REAL,
    product_id TEXT,
    product_url TEXT,
    image_url TEXT,
    image_url_downloaded TEXT,
    local_image_path TEXT,
    local_image_by_order_path TEXT,
    image_download_status TEXT,
    item_tags TEXT,
    payment_method TEXT,
    shipping_address TEXT,
    source TEXT,
    title_source TEXT,
    FOREIGN KEY(order_id) REFERENCES orders(order_id)
);

CREATE TABLE IF NOT EXISTS categories (
    name TEXT PRIMARY KEY,
    sort_order INTEGER DEFAULT 0,
    user_created INTEGER NOT NULL DEFAULT 0,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS main_purposes (
    name TEXT PRIMARY KEY,
    sort_order INTEGER DEFAULT 0,
    user_created INTEGER NOT NULL DEFAULT 0,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS refunds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    refund_id TEXT,
    order_id TEXT,
    status TEXT,
    refund_amount REAL,
    currency TEXT,
    reason TEXT,
    shop TEXT,
    created_at TEXT,
    product_titles TEXT,
    product_count INTEGER,
    products_json TEXT,
    raw_json TEXT,
    item_price REAL,
    amount_source TEXT,
    trade_order_line_id TEXT,
    UNIQUE(refund_id, order_id, status, created_at)
);

CREATE INDEX IF NOT EXISTS idx_items_order ON items(order_id);
CREATE INDEX IF NOT EXISTS idx_items_category ON items(category);
CREATE INDEX IF NOT EXISTS idx_items_title ON items(title);
CREATE INDEX IF NOT EXISTS idx_orders_date ON orders(order_date);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS idx_refunds_order ON refunds(order_id);

-- Map duplicate item identities (name+image) onto a canonical group_key
CREATE TABLE IF NOT EXISTS item_group_merges (
    source_group_key TEXT PRIMARY KEY,
    target_group_key TEXT NOT NULL,
    merged_at TEXT
);

CREATE TABLE IF NOT EXISTS package_places (
    tracking_number TEXT PRIMARY KEY,
    city TEXT,
    state TEXT,
    country TEXT,
    location TEXT,
    fetched_at TEXT,
    error TEXT
);
"""

INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_items_display ON items(display_name);
CREATE INDEX IF NOT EXISTS idx_items_group_key ON items(group_key);
CREATE INDEX IF NOT EXISTS idx_items_order_title ON items(order_title);
CREATE INDEX IF NOT EXISTS idx_items_image_key ON items(image_key);
CREATE INDEX IF NOT EXISTS idx_items_main_purpose ON items(main_purpose);
CREATE INDEX IF NOT EXISTS idx_item_group_merges_target ON item_group_merges(target_group_key);
"""

DEFAULT_CATEGORIES = [
    "Unknown / Uncategorized",
]

DEFAULT_MAIN_PURPOSE = "Unknown"


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = Path(db_path or DB_PATH)
    ensure_data_dir()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    # Tables first, then column migrations, then indexes that depend on new cols
    conn.executescript(SCHEMA_SQL)
    _migrate_columns(conn)
    _backfill_main_purpose(conn)
    try:
        conn.executescript(INDEX_SQL)
    except sqlite3.OperationalError:
        pass
    seed_default_categories(conn)
    seed_default_main_purposes(conn)
    ensure_tag_tables(conn)
    conn.commit()


def _backfill_main_purpose(conn: sqlite3.Connection) -> None:
    """Ensure every item has Main Purpose (default Unknown)."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()}
    if "main_purpose" not in cols:
        return
    conn.execute(
        """
        UPDATE items
        SET main_purpose = ?
        WHERE main_purpose IS NULL OR TRIM(main_purpose) = ''
        """,
        (DEFAULT_MAIN_PURPOSE,),
    )
    # Register any purpose strings already used on items
    for row in conn.execute(
        """
        SELECT DISTINCT TRIM(main_purpose) AS name
        FROM items
        WHERE main_purpose IS NOT NULL AND TRIM(main_purpose) != ''
        """
    ).fetchall():
        name = (row["name"] if isinstance(row, sqlite3.Row) else row[0]) or ""
        if name:
            try:
                ensure_main_purpose(conn, name, user_created=False)
            except ValueError:
                pass


def _migrate_columns(conn: sqlite3.Connection) -> None:
    """Add columns that older DBs may lack."""
    migrations = {
        "orders": {
            "refund_amount_total": "REAL DEFAULT 0",
            "notes": "TEXT",
            # originals for user edits / reset
            "order_total_original": "REAL",
            "subtotal_est_original": "REAL",
            "discount_est_original": "REAL",
        },
        "items": {
            "display_name": "TEXT",
            "order_title": "TEXT",
            "group_key": "TEXT",
            "image_key": "TEXT",
            "category_method": "TEXT",
            "main_purpose": "TEXT DEFAULT 'Unknown'",
            "sku_attributes": "TEXT",
            "sku_id": "TEXT",
            "price_paid_before_tax": "REAL",
            "image_url_downloaded": "TEXT",
            "local_image_path": "TEXT",
            "local_image_by_order_path": "TEXT",
            "image_id": "INTEGER",
            "order_line_id": "TEXT",
            "image_download_status": "TEXT",
            "item_tags": "TEXT",
            "payment_method": "TEXT",
            "shipping_address": "TEXT",
            "source": "TEXT",
            "title_source": "TEXT",
            "unit_price_original": "REAL",
            "line_total_original": "REAL",
            "qty_original": "INTEGER",
        },
        "categories": {
            "user_created": "INTEGER NOT NULL DEFAULT 0",
            "created_at": "TEXT",
        },
        "refunds": {
            "item_price": "REAL",
            "amount_source": "TEXT",
            "trade_order_line_id": "TEXT",
            "currency": "TEXT",
            "reason": "TEXT",
            "shop": "TEXT",
            "product_titles": "TEXT",
            "product_count": "INTEGER",
            "products_json": "TEXT",
            "raw_json": "TEXT",
            "refund_amount_original": "REAL",
        },
    }
    for table, cols in migrations.items():
        existing = {
            r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if not existing:
            continue
        for col, decl in cols.items():
            if col not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS order_image_phash (
            item_id INTEGER NOT NULL,
            path TEXT NOT NULL,
            mtime REAL,
            size INTEGER,
            ahash TEXT,
            dhash TEXT,
            hist_blob BLOB,
            orb_blob BLOB,
            clip_blob BLOB,
            updated_at TEXT,
            PRIMARY KEY (item_id, path)
        )
        """
    )
    ph_cols = {
        r[1]
        for r in conn.execute("PRAGMA table_info(order_image_phash)").fetchall()
    }
    if "hist_blob" not in ph_cols:
        conn.execute("ALTER TABLE order_image_phash ADD COLUMN hist_blob BLOB")
    if "orb_blob" not in ph_cols:
        conn.execute("ALTER TABLE order_image_phash ADD COLUMN orb_blob BLOB")
    if "clip_blob" not in ph_cols:
        conn.execute("ALTER TABLE order_image_phash ADD COLUMN clip_blob BLOB")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS images (
            id INTEGER PRIMARY KEY,
            dhash TEXT NOT NULL,
            width INTEGER,
            height INTEGER,
            canonical_path TEXT NOT NULL,
            file_sha256 TEXT,
            byte_size INTEGER,
            created_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_images_dhash ON images(dhash);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_images_file_sha ON images(file_sha256)
            WHERE file_sha256 IS NOT NULL;

        CREATE TABLE IF NOT EXISTS image_files (
            id INTEGER PRIMARY KEY,
            image_id INTEGER NOT NULL REFERENCES images(id),
            path TEXT NOT NULL UNIQUE,
            order_id TEXT,
            file_sha256 TEXT,
            match_method TEXT NOT NULL,
            byte_size INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_image_files_sha ON image_files(file_sha256);
        CREATE INDEX IF NOT EXISTS idx_image_files_order ON image_files(order_id);
        """
    )


def seed_default_categories(conn: sqlite3.Connection) -> None:
    """Only seed built-in names on a brand-new empty categories table.
    Do not re-insert defaults after the user prunes unused categories.
    """
    n = conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0]
    if n > 0:
        return
    for i, name in enumerate(DEFAULT_CATEGORIES):
        conn.execute(
            "INSERT OR IGNORE INTO categories(name, sort_order, user_created) VALUES (?,?,0)",
            (name, i),
        )


def ensure_category(
    conn: sqlite3.Connection, name: str, user_created: bool = False
) -> str:
    name = (name or "").strip()
    if not name:
        raise ValueError("empty category")
    row = conn.execute(
        "SELECT name FROM categories WHERE name = ? COLLATE NOCASE", (name,)
    ).fetchone()
    if row:
        return row["name"]
    max_sort = conn.execute(
        "SELECT COALESCE(MAX(sort_order),0) m FROM categories"
    ).fetchone()["m"]
    conn.execute(
        """
        INSERT INTO categories(name, sort_order, user_created, created_at)
        VALUES (?, ?, ?, datetime('now'))
        """,
        (name, max_sort + 1, 1 if user_created else 0),
    )
    return name


def seed_default_main_purposes(conn: sqlite3.Connection) -> None:
    """Seed Unknown once if the main_purposes table is empty."""
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    if "main_purposes" not in tables:
        return
    n = conn.execute("SELECT COUNT(*) FROM main_purposes").fetchone()[0]
    if n > 0:
        return
    conn.execute(
        """
        INSERT OR IGNORE INTO main_purposes(name, sort_order, user_created, created_at)
        VALUES (?, 0, 0, datetime('now'))
        """,
        (DEFAULT_MAIN_PURPOSE,),
    )


def ensure_main_purpose(
    conn: sqlite3.Connection, name: str, user_created: bool = False
) -> str:
    name = (name or "").strip()
    if not name:
        raise ValueError("empty main purpose")
    # Ensure table exists (older DBs after migration path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS main_purposes (
            name TEXT PRIMARY KEY,
            sort_order INTEGER DEFAULT 0,
            user_created INTEGER NOT NULL DEFAULT 0,
            created_at TEXT
        )
        """
    )
    row = conn.execute(
        "SELECT name FROM main_purposes WHERE name = ? COLLATE NOCASE", (name,)
    ).fetchone()
    if row:
        return row["name"]
    max_sort = conn.execute(
        "SELECT COALESCE(MAX(sort_order),0) m FROM main_purposes"
    ).fetchone()["m"]
    conn.execute(
        """
        INSERT INTO main_purposes(name, sort_order, user_created, created_at)
        VALUES (?, ?, ?, datetime('now'))
        """,
        (name, max_sort + 1, 1 if user_created else 0),
    )
    return name


def item_display_expr(alias: str = "i") -> str:
    """SQL expression for effective name: rename → order-page title → title."""
    return (
        f"COALESCE(NULLIF(TRIM({alias}.display_name),''), "
        f"NULLIF(TRIM({alias}.order_title),''), "
        f"NULLIF(TRIM({alias}.title),''), '(untitled)')"
    )


def item_raw_group_expr(alias: str = "i") -> str:
    """Stored identity only (before merge remapping)."""
    return (
        f"COALESCE(NULLIF(TRIM({alias}.group_key),''), "
        f"'legacy:' || {item_display_expr(alias)})"
    )


def item_image_identity_expr(alias: str = "i") -> str:
    """Same main picture is one item. image_id is the visual match; URL key is the fallback."""
    return (
        f"CASE "
        f"WHEN {alias}.image_id IS NOT NULL THEN 'img:' || {alias}.image_id "
        f"WHEN NULLIF(TRIM({alias}.image_key),'') IS NOT NULL "
        f"THEN 'imgkey:' || {alias}.image_key "
        f"ELSE {item_raw_group_expr(alias)} "
        f"END"
    )


def item_group_expr(alias: str = "i") -> str:
    """Effective group after image identity and manual merges."""
    ident = item_image_identity_expr(alias)
    raw = item_raw_group_expr(alias)
    return (
        f"COALESCE("
        f"(SELECT m.target_group_key FROM item_group_merges m "
        f"WHERE m.source_group_key = {ident} OR m.source_group_key = {raw} "
        f"LIMIT 1), "
        f"{ident})"
    )


def resolve_merge_target(conn: sqlite3.Connection, group_key: str) -> str:
    """Follow merge chain to the canonical group_key."""
    key = (group_key or "").strip()
    if not key:
        return key
    seen: set[str] = set()
    while key and key not in seen:
        seen.add(key)
        row = conn.execute(
            "SELECT target_group_key FROM item_group_merges WHERE source_group_key=?",
            (key,),
        ).fetchone()
        if not row:
            break
        nxt = (row["target_group_key"] if isinstance(row, sqlite3.Row) else row[0]) or ""
        nxt = str(nxt).strip()
        if not nxt or nxt == key:
            break
        key = nxt
    return key


def merge_item_groups(
    conn: sqlite3.Connection,
    group_keys: list[str],
    *,
    target_group_key: str | None = None,
) -> dict:
    """
    Merge multiple name+image identities into one.

    `target_group_key` defaults to the first key. All other keys map to target
    via item_group_merges (survives rebuild of raw group_key from title/image).
    """
    keys = []
    for k in group_keys or []:
        s = (k or "").strip()
        if s and s not in keys:
            keys.append(s)
    if len(keys) < 2:
        raise ValueError("Select at least two items to merge")

    target = (target_group_key or keys[0]).strip()
    if not target:
        raise ValueError("target_group_key required")
    target = resolve_merge_target(conn, target)

    # Never create a self-merge loop: if target was previously merged away, use resolved
    sources = [k for k in keys if resolve_merge_target(conn, k) != target or k != target]
    # Include every selected key that isn't already the target
    sources = []
    for k in keys:
        if k == target:
            continue
        sources.append(k)

    if not sources:
        raise ValueError("Nothing to merge — all already the same identity")

    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat()
    mapped = 0
    for src in sources:
        src_resolved = resolve_merge_target(conn, src)
        if src_resolved == target:
            # already points (transitively) at target — still record direct map
            pass
        # Point this source at target
        conn.execute(
            """
            INSERT INTO item_group_merges(source_group_key, target_group_key, merged_at)
            VALUES (?,?,?)
            ON CONFLICT(source_group_key) DO UPDATE SET
                target_group_key=excluded.target_group_key,
                merged_at=excluded.merged_at
            """,
            (src, target, now),
        )
        mapped += 1
        # Rewire anything that previously targeted this source → target
        conn.execute(
            """
            UPDATE item_group_merges
            SET target_group_key=?, merged_at=?
            WHERE target_group_key=? AND source_group_key != ?
            """,
            (target, now, src, target),
        )
        # If source_resolved was an intermediate, also map it
        if src_resolved and src_resolved != target and src_resolved != src:
            conn.execute(
                """
                INSERT INTO item_group_merges(source_group_key, target_group_key, merged_at)
                VALUES (?,?,?)
                ON CONFLICT(source_group_key) DO UPDATE SET
                    target_group_key=excluded.target_group_key,
                    merged_at=excluded.merged_at
                """,
                (src_resolved, target, now),
            )

    # Safety: no row may map to itself
    conn.execute(
        "DELETE FROM item_group_merges WHERE source_group_key = target_group_key"
    )

    return {
        "ok": True,
        "target_group_key": target,
        "merged_sources": sources,
        "mapped": mapped,
        "message": f"Merged {len(sources) + 1} identities into one",
    }


def unmerge_picture(conn: sqlite3.Connection, group_key: str, source_key: str) -> dict:
    """Split one picture back out of a merged item group."""
    group_key = resolve_merge_target(conn, (group_key or "").strip())
    source_key = (source_key or "").strip()
    if not group_key or not source_key:
        raise ValueError("group_key and source_key required")
    if source_key == group_key:
        raise ValueError("That picture is this group. Unmerge one of the other pictures.")

    ident = item_image_identity_expr("i")
    group_expr = item_group_expr("i")
    rows = conn.execute(
        f"""
        SELECT DISTINCT i.group_key AS raw_key
        FROM items i
        JOIN orders o ON o.order_id = i.order_id
        WHERE {group_expr} = ? AND {ident} = ?
        """,
        (group_key, source_key),
    ).fetchall()
    sources = {source_key}
    for row in rows:
        raw = (row["raw_key"] or "").strip()
        if raw and raw != group_key:
            sources.add(raw)

    removed = 0
    for src in sources:
        if src == group_key:
            continue
        cur = conn.execute(
            "DELETE FROM item_group_merges WHERE source_group_key=?",
            (src,),
        )
        removed += cur.rowcount
    if removed == 0:
        raise ValueError("That picture is grouped because it is the same picture, not a manual merge.")
    return {
        "ok": True,
        "group_key": group_key,
        "source_group_key": source_key,
        "removed": removed,
        "message": "Split that picture back into its own item",
    }


def rows_to_dicts(rows) -> list[dict]:
    return [dict(r) for r in rows]


def ensure_tag_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS tags (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL COLLATE NOCASE UNIQUE
        );
        CREATE TABLE IF NOT EXISTS item_tag (
            item_id INTEGER NOT NULL,
            tag_id INTEGER NOT NULL,
            PRIMARY KEY (item_id, tag_id)
        );
        CREATE INDEX IF NOT EXISTS idx_item_tag_tag ON item_tag(tag_id);
        """
    )


def normalize_tag(name: str) -> str:
    return " ".join((name or "").replace(",", " ").split())


def split_tag_list(raw) -> list[str]:
    if isinstance(raw, list):
        parts = [str(x) for x in raw]
    else:
        parts = str(raw or "").replace("\n", ",").split(",")
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        name = " ".join(part.split())
        key = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        out.append(name[:40])
    return out


def tags_for_items(conn: sqlite3.Connection, item_ids: list[int]) -> list[str]:
    ids = [int(i) for i in item_ids if i]
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(
        f"""
        SELECT t.name
        FROM tags t
        JOIN item_tag it ON it.tag_id = t.id
        WHERE it.item_id IN ({placeholders})
        GROUP BY t.id
        ORDER BY t.name COLLATE NOCASE
        """,
        ids,
    ).fetchall()
    return [row["name"] for row in rows]


def all_tag_names(conn: sqlite3.Connection) -> list[str]:
    return [
        row["name"]
        for row in conn.execute("SELECT name FROM tags ORDER BY name COLLATE NOCASE").fetchall()
    ]


def set_item_tags(conn: sqlite3.Connection, item_ids: list[int], names: list[str]) -> list[str]:
    """Replace the tag list on every given line. Returns the saved names."""
    ids = [int(i) for i in item_ids if i]
    saved = split_tag_list(names)
    if ids:
        placeholders = ",".join("?" * len(ids))
        conn.execute(f"DELETE FROM item_tag WHERE item_id IN ({placeholders})", ids)
    tag_ids = []
    for name in saved:
        conn.execute("INSERT INTO tags(name) VALUES (?) ON CONFLICT(name) DO NOTHING", (name,))
        row = conn.execute("SELECT id FROM tags WHERE name = ? COLLATE NOCASE", (name,)).fetchone()
        if row:
            tag_ids.append(int(row["id"]))
    for item_id in ids:
        for tag_id in tag_ids:
            conn.execute(
                "INSERT OR IGNORE INTO item_tag(item_id, tag_id) VALUES (?,?)",
                (item_id, tag_id),
            )
    return saved
