"""
Build or refresh Aliexpress/data/aliexpress.sqlite.

Item rules:
  - Names come from the **order page** (order list / detail), not product-page OG.
  - group_key = order title + order image → same name + different image = separate groups.

Modes:
  py -3.12 build_sqlite.py --empty      # empty DB only (preferred for live scrape)
  py -3.12 build_sqlite.py --from-csv   # OPTIONAL: import old Downloads exports
  py -3.12 build_sqlite.py --from-db PATH

For a fresh scrape that ignores all history, use:
  py -3.12 reset_db.py
  py -3.12 scrape_orders.py
"""
from __future__ import annotations

import argparse
import csv
import json
import shutil
import sqlite3
import sys
from pathlib import Path

from config import DB_PATH, IMPORT_ROOT, ensure_data_dir
from db import DEFAULT_CATEGORIES, connect, ensure_category, ensure_schema
from item_identity import (
    group_key,
    image_key,
    is_product_page_title_source,
    pick_order_page_title,
)


def to_float(v):
    if v is None or str(v).strip() == "":
        return None
    try:
        return float(v)
    except Exception:
        return None


def to_int(v):
    if v is None or str(v).strip() == "":
        return None
    try:
        return int(float(v))
    except Exception:
        return None


def print_stats(conn: sqlite3.Connection, label: str = "DB") -> None:
    n_orders = conn.execute("SELECT COUNT(*) c FROM orders").fetchone()["c"]
    n_items = conn.execute("SELECT COUNT(*) c FROM items").fetchone()["c"]
    n_cats = conn.execute("SELECT COUNT(*) c FROM categories").fetchone()["c"]
    try:
        n_refunds = conn.execute("SELECT COUNT(*) c FROM refunds").fetchone()["c"]
    except Exception:
        n_refunds = 0
    n_groups = conn.execute(
        "SELECT COUNT(DISTINCT group_key) c FROM items WHERE group_key IS NOT NULL AND group_key!=''"
    ).fetchone()["c"]
    n_order_titles = conn.execute(
        "SELECT COUNT(*) c FROM items WHERE order_title IS NOT NULL AND TRIM(order_title)!=''"
    ).fetchone()["c"]
    dr = conn.execute(
        """
        SELECT MIN(order_date), MAX(order_date)
        FROM orders
        WHERE order_date IS NOT NULL AND order_date != ''
        """
    ).fetchone()
    print(f"{label}: {DB_PATH}")
    print(f"  orders: {n_orders}")
    print(f"  items: {n_items}")
    print(f"  item groups (name+image): {n_groups}")
    print(f"  items with order_title: {n_order_titles}")
    print(f"  refunds: {n_refunds}")
    print(f"  categories: {n_cats}")
    print(f"  date range: {dr[0]} -> {dr[1]}")


def wipe_db() -> None:
    ensure_data_dir()
    if DB_PATH.exists():
        # remove WAL sidecars too
        for p in (
            DB_PATH,
            Path(str(DB_PATH) + "-wal"),
            Path(str(DB_PATH) + "-shm"),
        ):
            if p.exists():
                p.unlink()
        print(f"Deleted {DB_PATH}")


def load_order_page_title_index() -> tuple[dict[tuple[str, str], str], dict[str, str]]:
    """
    Map (order_id, product_id) / image keys from orders_with_items.json
    (order list / order page titles), plus global product_id → title.
    """
    path = IMPORT_ROOT / "orders_with_items.json"
    index: dict[tuple[str, str], str] = {}
    by_pid: dict[str, str] = {}
    if not path.exists():
        return index, by_pid
    data = json.loads(path.read_text(encoding="utf-8"))
    for o in data.get("orders") or []:
        oid = str(o.get("order_id") or "").strip()
        if not oid:
            continue
        for it in o.get("items") or []:
            title = (it.get("title") or "").strip()
            if not title:
                continue
            pid = str(it.get("product_id") or "").strip()
            if pid:
                index[(oid, f"pid:{pid}")] = title
                by_pid.setdefault(pid, title)
            img = (it.get("image_url") or "").strip()
            if img:
                index[(oid, f"img:{image_key(img)}")] = title
            index[(oid, f"title:{(title or '').lower()}")] = title
    print(
        f"Order-page title index: {len(index)} keys, {len(by_pid)} product_ids from {path.name}"
    )
    return index, by_pid


def resolve_order_title(
    row: dict,
    title_index: dict[tuple[str, str], str],
    by_pid: dict[str, str] | None = None,
) -> tuple[str | None, str]:
    oid = (row.get("order_id") or "").strip()
    raw_title = row.get("title")
    title_source = row.get("title_source")
    source = row.get("source")
    pid = (row.get("product_id") or "").strip()
    img = row.get("image_url") or row.get("image_url_downloaded")
    by_pid = by_pid or {}

    fallback = None
    if oid and pid and (oid, f"pid:{pid}") in title_index:
        fallback = title_index[(oid, f"pid:{pid}")]
    elif oid and img:
        ik = image_key(img)
        if (oid, f"img:{ik}") in title_index:
            fallback = title_index[(oid, f"img:{ik}")]
    if not fallback and pid and pid in by_pid:
        fallback = by_pid[pid]

    # If CSV title is product-page OG, force fallback from order JSON
    if is_product_page_title_source(title_source) and fallback:
        return fallback, "order_page:from_orders_json"

    title, src = pick_order_page_title(
        title=raw_title,
        title_source=title_source,
        source=source,
        fallback_title=fallback,
    )
    if (not title or is_product_page_title_source(src)) and fallback:
        return fallback, "order_page:from_orders_json"
    return title, src


def make_item_row(
    r: dict,
    title_index: dict[tuple[str, str], str],
    by_pid: dict[str, str] | None = None,
) -> dict | None:
    oid = (r.get("order_id") or "").strip()
    if not oid:
        return None

    order_title, title_src = resolve_order_title(r, title_index, by_pid=by_pid)
    # Canonical title stored is the order-page name
    title = order_title
    img = r.get("image_url") or r.get("image_url_downloaded")
    local_img = r.get("local_image_path") or r.get("local_image_by_order_path")
    ik = image_key(img, local_img)
    gk = group_key(
        order_title,
        image_url=img,
        local_image_path=local_img,
        product_id=r.get("product_id"),
    )
    cat = (r.get("category") or "Unknown / Uncategorized").strip() or "Unknown / Uncategorized"

    return {
        "order_id": oid,
        "item_index": to_int(r.get("item_index")),
        "title": title,
        "order_title": order_title,
        "display_name": None,
        "group_key": gk,
        "image_key": ik or None,
        "category": cat,
        "category_method": r.get("category_method") or "auto",
        "sku_attributes": r.get("sku_attributes"),
        "sku_id": r.get("sku_id"),
        "qty": to_int(r.get("qty")),
        "unit_price": to_float(r.get("unit_price")),
        "line_total": to_float(r.get("line_total")),
        "price_paid_before_tax": to_float(r.get("price_paid_before_tax")),
        "product_id": r.get("product_id"),
        "product_url": r.get("product_url"),
        "image_url": r.get("image_url"),
        "image_url_downloaded": r.get("image_url_downloaded"),
        "local_image_path": r.get("local_image_path"),
        "local_image_by_order_path": r.get("local_image_by_order_path"),
        "image_download_status": r.get("image_download_status"),
        "item_tags": r.get("item_tags"),
        "payment_method": r.get("payment_method"),
        "shipping_address": r.get("shipping_address"),
        "source": r.get("source"),
        "title_source": title_src,
    }


def import_refunds_from_legacy_db(conn: sqlite3.Connection) -> int:
    legacy = IMPORT_ROOT / "aliexpress_orders.sqlite"
    if not legacy.exists():
        return 0
    src = sqlite3.connect(str(legacy))
    src.row_factory = sqlite3.Row
    try:
        tables = {
            r[0]
            for r in src.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "refunds" not in tables:
            return 0
        cols = [r[1] for r in src.execute("PRAGMA table_info(refunds)").fetchall()]
        rows = src.execute("SELECT * FROM refunds").fetchall()
        n = 0
        for r in rows:
            d = {c: r[c] for c in cols}
            conn.execute(
                """
                INSERT OR IGNORE INTO refunds (
                    refund_id, order_id, status, refund_amount, currency, reason, shop,
                    created_at, product_titles, product_count, products_json, raw_json,
                    item_price, amount_source, trade_order_line_id
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    d.get("refund_id"),
                    d.get("order_id"),
                    d.get("status"),
                    d.get("refund_amount"),
                    d.get("currency"),
                    d.get("reason"),
                    d.get("shop"),
                    d.get("created_at"),
                    d.get("product_titles"),
                    d.get("product_count"),
                    d.get("products_json"),
                    d.get("raw_json"),
                    d.get("item_price"),
                    d.get("amount_source"),
                    d.get("trade_order_line_id"),
                ),
            )
            n += 1
        conn.execute(
            """
            UPDATE orders
            SET refund_amount_total = (
                SELECT COALESCE(SUM(r.refund_amount), 0)
                FROM refunds r WHERE r.order_id = orders.order_id
            )
            """
        )
        print(f"Imported {n} refunds from legacy DB")
        return n
    finally:
        src.close()


def import_from_exports(force: bool = True) -> None:
    items_csv = IMPORT_ROOT / "order_items_all_with_images.csv"
    if not items_csv.exists():
        items_csv = IMPORT_ROOT / "order_items_all_with_category.csv"
    if not items_csv.exists():
        items_csv = IMPORT_ROOT / "order_items_all.csv"
    if not items_csv.exists():
        raise SystemExit(f"No items CSV found under {IMPORT_ROOT}")

    orders_json = IMPORT_ROOT / "orders_with_items.json"
    ensure_data_dir()
    if force or DB_PATH.exists():
        wipe_db()

    title_index, by_pid = load_order_page_title_index()
    conn = connect()
    ensure_schema(conn)
    cur = conn.cursor()

    order_meta: dict = {}
    if orders_json.exists():
        data = json.loads(orders_json.read_text(encoding="utf-8"))
        for o in data.get("orders", []):
            order_meta[str(o.get("order_id"))] = o

    with items_csv.open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))

    orders: dict = {}
    for r in rows:
        oid = (r.get("order_id") or "").strip()
        if not oid:
            continue
        if oid not in orders:
            meta = order_meta.get(oid, {})
            orders[oid] = {
                "order_id": oid,
                "order_date": r.get("order_date")
                or meta.get("date")
                or meta.get("date_raw"),
                "status": r.get("order_status") or meta.get("status"),
                "store": r.get("store") or meta.get("store"),
                "order_total": to_float(
                    r.get("order_total")
                    if r.get("order_total") not in (None, "")
                    else meta.get("order_total")
                ),
                "subtotal_est": to_float(
                    r.get("order_subtotal_est")
                    if r.get("order_subtotal_est") not in (None, "")
                    else meta.get("subtotal_est")
                ),
                "discount_est": to_float(
                    r.get("order_discount_est")
                    if r.get("order_discount_est") not in (None, "")
                    else meta.get("discount_est")
                ),
                "completeness": r.get("order_completeness") or meta.get("completeness"),
                "detail_url": r.get("detail_url") or meta.get("detail_url"),
                "tracking_url": r.get("tracking_url") or meta.get("tracking_url"),
                "shipping_address": r.get("shipping_address")
                or meta.get("shipping_address"),
                "payment_method": r.get("payment_method"),
                "item_count": 0,
                "notes": None,
                "refund_amount_total": 0,
            }
        orders[oid]["item_count"] += 1
        for k in (
            "status",
            "store",
            "detail_url",
            "tracking_url",
            "shipping_address",
            "payment_method",
        ):
            if not orders[oid].get(k):
                key = "order_status" if k == "status" else k
                if r.get(key):
                    orders[oid][k] = r.get(key)
        if orders[oid]["order_total"] is None:
            orders[oid]["order_total"] = to_float(r.get("order_total"))

    cur.executemany(
        """
        INSERT INTO orders (
            order_id, order_date, status, store, order_total, subtotal_est, discount_est,
            completeness, detail_url, tracking_url, shipping_address, payment_method,
            item_count, notes, refund_amount_total
        ) VALUES (
            :order_id, :order_date, :status, :store, :order_total, :subtotal_est, :discount_est,
            :completeness, :detail_url, :tracking_url, :shipping_address, :payment_method,
            :item_count, :notes, :refund_amount_total
        )
        """,
        list(orders.values()),
    )

    item_rows = []
    product_page_fixed = 0
    for r in rows:
        item = make_item_row(r, title_index, by_pid=by_pid)
        if not item:
            continue
        if (item.get("title_source") or "").startswith("order_page:from_orders_json"):
            product_page_fixed += 1
        item_rows.append(item)

    cur.executemany(
        """
        INSERT INTO items (
            order_id, item_index, title, order_title, display_name, group_key, image_key,
            category, category_method, sku_attributes, sku_id, qty, unit_price, line_total,
            price_paid_before_tax, product_id, product_url, image_url, image_url_downloaded,
            local_image_path, local_image_by_order_path, image_download_status, item_tags,
            payment_method, shipping_address, source, title_source
        ) VALUES (
            :order_id, :item_index, :title, :order_title, :display_name, :group_key, :image_key,
            :category, :category_method, :sku_attributes, :sku_id, :qty, :unit_price, :line_total,
            :price_paid_before_tax, :product_id, :product_url, :image_url, :image_url_downloaded,
            :local_image_path, :local_image_by_order_path, :image_download_status, :item_tags,
            :payment_method, :shipping_address, :source, :title_source
        )
        """,
        item_rows,
    )

    cats = sorted({(r["category"] or "Unknown / Uncategorized") for r in item_rows})
    all_cats = list(dict.fromkeys(DEFAULT_CATEGORIES + cats))
    for i, c in enumerate(all_cats):
        ensure_category(conn, c, user_created=False)
        conn.execute("UPDATE categories SET sort_order=? WHERE name=?", (i, c))

    import_refunds_from_legacy_db(conn)

    conn.commit()
    print(f"Product-page titles replaced from order JSON: {product_page_fixed}")
    print_stats(conn, "Rebuilt from exports")
    conn.close()


def migrate_from_db(source: Path, force: bool = True) -> None:
    """Legacy path — prefer import_from_exports for correct order titles / group keys."""
    if not source.exists():
        raise SystemExit(f"Source DB not found: {source}")
    print("Note: migrating raw DB; group_key/order_title recomputed after copy.")
    if force:
        wipe_db()
    elif DB_PATH.exists():
        raise SystemExit(f"{DB_PATH} exists; use --force")

    shutil.copy2(source, DB_PATH)
    conn = connect()
    ensure_schema(conn)
    title_index, by_pid = load_order_page_title_index()

    # Recompute order_title / group_key / image_key for every item
    rows = conn.execute("SELECT * FROM items").fetchall()
    for r in rows:
        d = dict(r)
        item = make_item_row(
            {
                "order_id": d.get("order_id"),
                "title": d.get("title"),
                "title_source": d.get("title_source"),
                "source": d.get("source"),
                "product_id": d.get("product_id"),
                "image_url": d.get("image_url"),
                "image_url_downloaded": d.get("image_url_downloaded"),
                "local_image_path": d.get("local_image_path"),
                "local_image_by_order_path": d.get("local_image_by_order_path"),
                "category": d.get("category"),
                "category_method": d.get("category_method"),
                "sku_attributes": d.get("sku_attributes"),
                "sku_id": d.get("sku_id"),
                "qty": d.get("qty"),
                "unit_price": d.get("unit_price"),
                "line_total": d.get("line_total"),
                "price_paid_before_tax": d.get("price_paid_before_tax"),
                "product_url": d.get("product_url"),
                "image_download_status": d.get("image_download_status"),
                "item_tags": d.get("item_tags"),
                "payment_method": d.get("payment_method"),
                "shipping_address": d.get("shipping_address"),
                "item_index": d.get("item_index"),
            },
            title_index,
            by_pid=by_pid,
        )
        if not item:
            continue
        conn.execute(
            """
            UPDATE items SET
              title=?, order_title=?, group_key=?, image_key=?, title_source=?
            WHERE id=?
            """,
            (
                item["title"],
                item["order_title"],
                item["group_key"],
                item["image_key"],
                item["title_source"],
                d["id"],
            ),
        )

    try:
        conn.execute(
            """
            UPDATE orders
            SET refund_amount_total = (
                SELECT COALESCE(SUM(r.refund_amount), 0)
                FROM refunds r WHERE r.order_id = orders.order_id
            )
            WHERE EXISTS (SELECT 1 FROM refunds r WHERE r.order_id = orders.order_id)
            """
        )
    except Exception:
        pass

    for row in conn.execute(
        "SELECT DISTINCT category FROM items WHERE category IS NOT NULL AND TRIM(category) != ''"
    ):
        ensure_category(conn, row["category"], user_created=False)

    conn.commit()
    print_stats(conn, "Migrated+rekeyed")
    conn.close()


def create_empty(force: bool = True) -> None:
    if force:
        wipe_db()
    elif DB_PATH.exists():
        raise SystemExit(f"{DB_PATH} exists")
    conn = connect()
    ensure_schema(conn)
    print_stats(conn, "Empty")
    conn.close()


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Build AliExpress SQLite database")
    p.add_argument("--force", action="store_true", default=True, help="Overwrite existing DB")
    p.add_argument("--keep", action="store_true", help="Do not overwrite if DB exists")
    p.add_argument("--empty", action="store_true", help="Create empty schema only")
    p.add_argument("--from-csv", action="store_true", help="Import from IMPORT_ROOT exports")
    p.add_argument("--from-db", type=str, default="", help="Copy/migrate from a .sqlite path")
    args = p.parse_args(argv)
    force = not args.keep

    if args.from_db:
        migrate_from_db(Path(args.from_db), force=force)
        return
    if args.from_csv:
        import_from_exports(force=force)
        return
    # Default: empty DB only — do NOT import historical Downloads data.
    # Live data comes from scrape_orders.py.
    if args.empty or True:
        create_empty(force=force)
        print("Empty DB only (no CSV/JSON import).")
        print("Run:  py -3.12 scrape_orders.py --reset-db")
        return


if __name__ == "__main__":
    main()
