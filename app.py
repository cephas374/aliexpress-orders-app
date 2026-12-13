"""
AliExpress Orders HTML5 app — Flask API + static UI.

Tabs / group views:
  - By Item Name (display_name or title; rename per line item)
  - By Order ID
  - By Month / Year
  - By Category (auto or manual)
  - Refunds
"""
from __future__ import annotations

import mimetypes
import sqlite3
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_file, send_from_directory

from config import (
    DB_PATH,
    HOST,
    IMPORT_ROOT,
    MEDIA_ROOT,
    ORDER_IMAGES_DIR,
    PORT,
    STATIC_DIR,
)
from db import (
    connect,
    ensure_category,
    ensure_schema,
    item_display_expr,
    item_group_expr,
    merge_item_groups,
    unmerge_picture,
    rows_to_dicts,
    tags_for_items,
    all_tag_names,
    set_item_tags,
)

app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")


def get_db():
    # Empty DB is OK (fresh scrape workflow). Creates schema if missing.
    conn = connect()
    ensure_schema(conn)
    return conn


def common_filters(prefix_orders: str = "o", prefix_items: str = "i"):
    q = (request.args.get("q") or "").strip()
    category = (request.args.get("category") or "").strip()
    main_purpose = (request.args.get("main_purpose") or "").strip()
    status = (request.args.get("status") or "").strip()
    date_from = (request.args.get("date_from") or "").strip()
    date_to = (request.args.get("date_to") or "").strip()
    uncategorized = request.args.get("uncategorized") == "1"
    has_refund = request.args.get("has_refund")
    return {
        "q": q,
        "category": category,
        "main_purpose": main_purpose,
        "status": status,
        "date_from": date_from,
        "date_to": date_to,
        "uncategorized": uncategorized,
        "has_refund": has_refund,
        "prefix_orders": prefix_orders,
        "prefix_items": prefix_items,
    }


def apply_item_filters(f: dict) -> tuple[list[str], list]:
    o, i = f["prefix_orders"], f["prefix_items"]
    where = ["1=1"]
    params: list = []
    if f["q"]:
        where.append(
            f"""(
            IFNULL({i}.title,'') LIKE ? OR IFNULL({i}.display_name,'') LIKE ?
            OR IFNULL({i}.product_id,'') LIKE ? OR {i}.order_id LIKE ?
            OR IFNULL({o}.store,'') LIKE ?
            )"""
        )
        like = f"%{f['q']}%"
        params.extend([like, like, like, like, like])
    if f["category"]:
        where.append(f"{i}.category = ?")
        params.append(f["category"])
    if f.get("main_purpose"):
        where.append(
            f"COALESCE(NULLIF(TRIM({i}.main_purpose),''), 'Unknown') = ?"
        )
        params.append(f["main_purpose"])
    if f["uncategorized"]:
        where.append(
            f"({i}.category IS NULL OR {i}.category='' OR {i}.category='Unknown / Uncategorized' OR {i}.category='Other')"
        )
    if f["status"]:
        where.append(f"IFNULL({o}.status,'') = ?")
        params.append(f["status"])
    if f["date_from"]:
        where.append(f"{o}.order_date >= ?")
        params.append(f["date_from"])
    if f["date_to"]:
        where.append(f"{o}.order_date <= ?")
        params.append(f["date_to"])
    if f["has_refund"] == "1":
        where.append(
            f"(COALESCE({o}.refund_amount_total,0) > 0 OR EXISTS (SELECT 1 FROM refunds r WHERE r.order_id={o}.order_id))"
        )
    elif f["has_refund"] == "0":
        where.append(
            f"(COALESCE({o}.refund_amount_total,0) = 0 AND NOT EXISTS (SELECT 1 FROM refunds r WHERE r.order_id={o}.order_id))"
        )
    return where, params


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/api/health")
def health():
    return jsonify(
        {
            "ok": True,
            "db": str(DB_PATH),
            "exists": DB_PATH.exists(),
            "media_root": str(MEDIA_ROOT),
            "order_images_dir": str(ORDER_IMAGES_DIR),
            "import_root": str(IMPORT_ROOT),
        }
    )


@app.get("/api/stats")
def stats():
    conn = get_db()
    cur = conn.cursor()
    out = {
        "orders": cur.execute("SELECT COUNT(*) c FROM orders").fetchone()["c"],
        "items": cur.execute("SELECT COUNT(*) c FROM items").fetchone()["c"],
        "categories": cur.execute("SELECT COUNT(*) c FROM categories").fetchone()["c"],
        "refunds": cur.execute("SELECT COUNT(*) c FROM refunds").fetchone()["c"],
        "date_min": cur.execute(
            "SELECT MIN(order_date) d FROM orders WHERE order_date IS NOT NULL AND order_date != ''"
        ).fetchone()["d"],
        "date_max": cur.execute(
            "SELECT MAX(order_date) d FROM orders WHERE order_date IS NOT NULL AND order_date != ''"
        ).fetchone()["d"],
        "total_spend": cur.execute(
            "SELECT ROUND(COALESCE(SUM(order_total),0),2) s FROM orders"
        ).fetchone()["s"],
        "total_refunds": cur.execute(
            "SELECT ROUND(COALESCE(SUM(refund_amount),0),2) s FROM refunds"
        ).fetchone()["s"],
        "user_categories": cur.execute(
            "SELECT COUNT(*) c FROM categories WHERE COALESCE(user_created,0)=1"
        ).fetchone()["c"],
        "renamed_items": cur.execute(
            "SELECT COUNT(*) c FROM items WHERE display_name IS NOT NULL AND TRIM(display_name) != ''"
        ).fetchone()["c"],
        "item_identities": cur.execute(
            "SELECT COUNT(DISTINCT group_key) c FROM items WHERE group_key IS NOT NULL AND group_key != ''"
        ).fetchone()["c"],
        "order_page_titles": cur.execute(
            "SELECT COUNT(*) c FROM items WHERE title_source LIKE 'order_page%'"
        ).fetchone()["c"],
    }
    out["by_status"] = rows_to_dicts(
        cur.execute(
            """
            SELECT COALESCE(status,'(none)') AS status, COUNT(*) AS order_count
            FROM orders GROUP BY status ORDER BY order_count DESC
            """
        ).fetchall()
    )
    conn.close()
    return jsonify(out)


def _label_items(conn, column: str) -> dict[str, list]:
    """Grouped app items under a category or main purpose name."""
    expr = item_group_expr("i")
    name = item_display_expr("i")
    label = (
        "COALESCE(NULLIF(TRIM(i.category), ''), 'Unknown / Uncategorized')"
        if column == "category"
        else "COALESCE(NULLIF(TRIM(i.main_purpose), ''), 'Unknown')"
    )
    rows = conn.execute(
        f"""
        SELECT {label} AS label,
               {expr} AS group_key,
               {name} AS name,
               MIN(i.id) AS item_id
        FROM items i
        JOIN orders o ON o.order_id = i.order_id
        GROUP BY label, {expr}
        ORDER BY name COLLATE NOCASE
        """
    ).fetchall()
    out: dict[str, list] = {}
    for row in rows:
        key = (row["label"] or "").casefold()
        out.setdefault(key, []).append(
            {
                "item_id": row["item_id"],
                "name": row["name"] or f"Item {row['item_id']}",
                "group_key": row["group_key"],
            }
        )
    return out


def _attach_label_items(conn, rows: list[dict], column: str) -> None:
    if request.args.get("items") != "1":
        return
    grouped = _label_items(conn, column)
    for row in rows:
        row["items"] = grouped.get((row.get("name") or "").casefold(), [])


@app.get("/api/categories")
def categories():
    conn = get_db()
    rows = rows_to_dicts(
        conn.execute(
            """
            SELECT c.name,
                   c.sort_order,
                   COALESCE(c.user_created, 0) AS user_created,
                   c.created_at,
                   COALESCE(i.cnt, 0) AS item_count
            FROM categories c
            LEFT JOIN (
                SELECT category, COUNT(*) cnt FROM items GROUP BY category
            ) i ON i.category = c.name
            ORDER BY c.sort_order, c.name
            """
        ).fetchall()
    )
    _attach_label_items(conn, rows, "category")
    conn.close()
    return jsonify(rows)


@app.post("/api/categories")
def add_category():
    data = request.get_json(force=True, silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    conn = get_db()
    try:
        final = ensure_category(conn, name, user_created=True)
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "name": final})


@app.get("/api/main-purposes")
def main_purposes():
    """Main Purpose values for the filter (catalog + usage counts)."""
    from db import DEFAULT_MAIN_PURPOSE, ensure_main_purpose

    conn = get_db()
    ensure_main_purpose(conn, DEFAULT_MAIN_PURPOSE, user_created=False)
    # Merge catalog table with item usage counts
    rows = rows_to_dicts(
        conn.execute(
            """
            SELECT p.name,
                   p.sort_order,
                   COALESCE(p.user_created, 0) AS user_created,
                   COALESCE(i.cnt, 0) AS item_count
            FROM main_purposes p
            LEFT JOIN (
                SELECT COALESCE(NULLIF(TRIM(main_purpose), ''), ?) AS name,
                       COUNT(*) AS cnt
                FROM items
                GROUP BY COALESCE(NULLIF(TRIM(main_purpose), ''), ?)
            ) i ON i.name = p.name COLLATE NOCASE
            ORDER BY
              CASE WHEN p.name = ? THEN 0 ELSE 1 END,
              p.sort_order,
              p.name
            """,
            (DEFAULT_MAIN_PURPOSE, DEFAULT_MAIN_PURPOSE, DEFAULT_MAIN_PURPOSE),
        ).fetchall()
    )
    # Also include any item values not yet in the catalog
    known = {r["name"].lower() for r in rows if r.get("name")}
    extras = rows_to_dicts(
        conn.execute(
            """
            SELECT COALESCE(NULLIF(TRIM(main_purpose), ''), ?) AS name,
                   COUNT(*) AS item_count
            FROM items
            GROUP BY COALESCE(NULLIF(TRIM(main_purpose), ''), ?)
            """,
            (DEFAULT_MAIN_PURPOSE, DEFAULT_MAIN_PURPOSE),
        ).fetchall()
    )
    for e in extras:
        if e["name"] and e["name"].lower() not in known:
            rows.append(
                {
                    "name": e["name"],
                    "sort_order": 999,
                    "user_created": 0,
                    "item_count": e["item_count"],
                }
            )
            ensure_main_purpose(conn, e["name"], user_created=False)
    _attach_label_items(conn, rows, "purpose")
    conn.commit()
    conn.close()
    if not rows:
        rows = [{"name": DEFAULT_MAIN_PURPOSE, "item_count": 0, "sort_order": 0}]
    return jsonify(rows)


@app.post("/api/main-purposes")
def add_main_purpose():
    from db import ensure_main_purpose

    data = request.get_json(force=True, silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    conn = get_db()
    try:
        final = ensure_main_purpose(conn, name, user_created=True)
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "name": final})


def _rename_label(conn, table: str, column: str, old: str, new: str) -> dict:
    old = (old or "").strip()
    new = (new or "").strip()
    if not old or not new:
        raise ValueError("name and new_name required")
    if old.casefold() == new.casefold():
        return {"ok": True, "name": old, "updated": 0}
    existing = conn.execute(
        f"SELECT name FROM {table} WHERE name = ? COLLATE NOCASE",
        (new,),
    ).fetchone()
    final = existing["name"] if existing else new
    if not existing:
        conn.execute(
            f"UPDATE {table} SET name=? WHERE name = ? COLLATE NOCASE",
            (final, old),
        )
    else:
        conn.execute(
            f"DELETE FROM {table} WHERE name = ? COLLATE NOCASE AND name != ?",
            (old, final),
        )
    cur = conn.execute(
        f"UPDATE items SET {column}=? WHERE {column} = ? COLLATE NOCASE",
        (final, old),
    )
    return {"ok": True, "name": final, "updated": cur.rowcount}


def _delete_label(conn, table: str, column: str, name: str, fallback: str) -> dict:
    name = (name or "").strip()
    if not name:
        raise ValueError("name required")
    if name.casefold() == fallback.casefold():
        raise ValueError(f"Cannot delete {fallback}")
    cur = conn.execute(
        f"UPDATE items SET {column}=? WHERE {column} = ? COLLATE NOCASE",
        (fallback, name),
    )
    conn.execute(f"DELETE FROM {table} WHERE name = ? COLLATE NOCASE", (name,))
    return {"ok": True, "deleted": name, "moved": cur.rowcount, "fallback": fallback}


@app.patch("/api/categories")
def rename_category():
    data = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    try:
        result = _rename_label(conn, "categories", "category", data.get("name"), data.get("new_name"))
        ensure_category(conn, result["name"], user_created=True)
        conn.commit()
        return jsonify(result)
    except ValueError as exc:
        conn.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    finally:
        conn.close()


@app.delete("/api/categories")
def delete_category():
    data = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    try:
        ensure_category(conn, "Unknown / Uncategorized", user_created=False)
        result = _delete_label(
            conn, "categories", "category", data.get("name"), "Unknown / Uncategorized"
        )
        conn.commit()
        return jsonify(result)
    except ValueError as exc:
        conn.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    finally:
        conn.close()


@app.patch("/api/main-purposes")
def rename_main_purpose():
    from db import DEFAULT_MAIN_PURPOSE, ensure_main_purpose

    data = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    try:
        result = _rename_label(
            conn, "main_purposes", "main_purpose", data.get("name"), data.get("new_name")
        )
        ensure_main_purpose(conn, result["name"], user_created=True)
        conn.commit()
        return jsonify(result)
    except ValueError as exc:
        conn.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    finally:
        conn.close()


@app.delete("/api/main-purposes")
def delete_main_purpose():
    from db import DEFAULT_MAIN_PURPOSE, ensure_main_purpose

    data = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    try:
        ensure_main_purpose(conn, DEFAULT_MAIN_PURPOSE, user_created=False)
        result = _delete_label(
            conn, "main_purposes", "main_purpose", data.get("name"), DEFAULT_MAIN_PURPOSE
        )
        conn.commit()
        return jsonify(result)
    except ValueError as exc:
        conn.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    finally:
        conn.close()


def order_price_amounts(order_ids: list[str]) -> dict[str, dict]:
    """Discount and subtotal dollars from the MCP price lines."""
    ids = [str(i) for i in order_ids if i]
    if not ids:
        return {}
    cache = Path.home() / ".config" / "aliexpress-mcp" / "cache.db"
    if not cache.is_file():
        return {}
    conn = sqlite3.connect(cache)
    try:
        placeholders = ",".join("?" * len(ids))
        rows = conn.execute(
            f"""
            SELECT order_id,
                   SUM(CASE WHEN amount_cents < 0 THEN amount_cents ELSE 0 END) AS discount_cents,
                   SUM(CASE WHEN key = 'subtotal' THEN amount_cents ELSE 0 END) AS subtotal_cents
            FROM order_price_lines
            WHERE order_id IN ({placeholders})
            GROUP BY order_id
            """,
            ids,
        ).fetchall()
    finally:
        conn.close()
    out = {}
    for order_id, discount_cents, subtotal_cents in rows:
        out[order_id] = {
            "discount_total": round(abs(discount_cents) / 100.0, 2) if discount_cents else None,
            "subtotal_amount": round(subtotal_cents / 100.0, 2) if subtotal_cents else None,
        }
    return out


def _to_float(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def line_cost_after_discount(item: dict, order: dict | None = None) -> float | None:
    """
    Paid cost for a line after discount.
    Prefer line_total; else prorate unit*qty by order discount/total when possible.
    """
    order = order or {}
    lt = _to_float(item.get("line_total"))
    if lt is not None:
        return round(lt, 4)
    unit = _to_float(item.get("unit_price"))
    qty = _to_float(item.get("qty")) or 1.0
    if unit is None:
        return None
    gross = unit * qty
    order_total = _to_float(order.get("order_total"))
    subtotal = _to_float(order.get("subtotal_est"))
    discount = _to_float(order.get("discount_est"))
    if order_total is not None and subtotal and subtotal > 0:
        return round(gross * (order_total / subtotal), 4)
    if discount is not None and subtotal and subtotal > 0:
        return round(gross * max(0.0, 1.0 - (discount / subtotal)), 4)
    return round(gross, 4)


def unit_cost_after_discount(item: dict, order: dict | None = None) -> float | None:
    paid = line_cost_after_discount(item, order)
    if paid is None:
        return None
    qty = _to_float(item.get("qty")) or 1.0
    if qty <= 0:
        return None
    return round(paid / qty, 4)


def build_group_detail(items: list[dict]) -> dict:
    """Stats + per-order breakdown for an item+image group (post-discount costs)."""
    rows = []
    for it in items:
        order_meta = {
            "order_total": it.get("order_total"),
            "subtotal_est": it.get("subtotal_est"),
            "discount_est": it.get("discount_est"),
        }
        line_paid = line_cost_after_discount(it, order_meta)
        unit_paid = unit_cost_after_discount(it, order_meta)
        qty = _to_float(it.get("qty")) or 1.0
        rows.append(
            {
                **it,
                "qty": qty,
                "line_paid": line_paid,
                "unit_paid": unit_paid,
                "order_date": it.get("order_date"),
            }
        )

    # chronological for first/last
    dated = [r for r in rows if r.get("order_date")]
    dated_asc = sorted(dated, key=lambda r: (r["order_date"] or "", r.get("id") or 0))
    unit_vals = [r["unit_paid"] for r in rows if r["unit_paid"] is not None]
    line_vals = [r["line_paid"] for r in rows if r["line_paid"] is not None]
    first_unit = next(
        (r["unit_paid"] for r in dated_asc if r["unit_paid"] is not None),
        unit_vals[0] if unit_vals else None,
    )
    last_unit = next(
        (r["unit_paid"] for r in reversed(dated_asc) if r["unit_paid"] is not None),
        unit_vals[-1] if unit_vals else None,
    )
    first_date = dated_asc[0]["order_date"] if dated_asc else None
    last_date = dated_asc[-1]["order_date"] if dated_asc else None

    stats = {
        "item_count": len(rows),
        "order_count": len({r.get("order_id") for r in rows if r.get("order_id")}),
        "total_qty": round(sum((_to_float(r.get("qty")) or 0) for r in rows), 2),
        "total_cost": 0.0,
        "average_cost": round(sum(unit_vals) / len(unit_vals), 2) if unit_vals else None,
        "average_line_cost": round(sum(line_vals) / len(line_vals), 2) if line_vals else None,
        "lowest": round(min(unit_vals), 2) if unit_vals else None,
        "highest": round(max(unit_vals), 2) if unit_vals else None,
        "first_price": round(first_unit, 2) if first_unit is not None else None,
        "last_price": round(last_unit, 2) if last_unit is not None else None,
        "first_date": first_date,
        "last_date": last_date,
        "refund_total": round(
            sum(
                {
                    r.get("order_id"): _to_float(r.get("refund_amount_total")) or 0
                    for r in rows
                    if r.get("order_id")
                }.values()
            ),
            2,
        ),
        "price_change": (
            round(last_unit - first_unit, 2)
            if first_unit is not None and last_unit is not None
            else None
        ),
        "price_basis": "after_discount",
    }

    # Per-order aggregation (right panel)
    by_order: dict[str, dict] = {}
    for r in rows:
        oid = r.get("order_id") or ""
        if oid not in by_order:
            by_order[oid] = {
                "order_id": oid,
                "order_date": r.get("order_date"),
                "status": r.get("order_status"),
                "store": r.get("order_store"),
                "detail_url": r.get("order_detail_url"),
                "order_total": r.get("order_total"),
                "refund_amount_total": r.get("refund_amount_total"),
                "line_count": 0,
                "qty": 0.0,
                "total_paid": 0.0,
                "unit_prices": [],
                "item_ids": [],
            }
        o = by_order[oid]
        o["line_count"] += 1
        o["qty"] += _to_float(r.get("qty")) or 0
        if r["line_paid"] is not None:
            o["total_paid"] += r["line_paid"]
        if r["unit_paid"] is not None:
            o["unit_prices"].append(r["unit_paid"])
        o["item_ids"].append(r.get("id"))
        if r.get("id") and not o.get("sample_item_id"):
            o["sample_item_id"] = r.get("id")
        # keep earliest date if mixed
        if (r.get("order_date") or "") < (o.get("order_date") or "9999"):
            o["order_date"] = r.get("order_date")

    orders = []
    for o in by_order.values():
        ups = o.pop("unit_prices")
        o["qty"] = round(o["qty"], 2)
        o["total_paid"] = round(o["total_paid"], 2)
        order_total = _to_float(o.get("order_total"))
        o["avg_unit_paid"] = (
            round(order_total / o["qty"], 2) if order_total is not None and o["qty"] else None
        )
        o["min_unit_paid"] = round(min(ups), 2) if ups else None
        o["max_unit_paid"] = round(max(ups), 2) if ups else None
        orders.append(o)
    orders.sort(key=lambda x: (x.get("order_date") or "", x.get("order_id") or ""), reverse=True)
    order_totals: list[float] = []
    for order in orders:
        amount = _to_float(order.get("order_total"))
        if amount is not None:
            order_totals.append(amount)
    stats["total_cost"] = round(sum(order_totals), 2) if order_totals else 0.0
    if stats["total_qty"]:
        stats["average_cost"] = round(stats["total_cost"] / stats["total_qty"], 2)

    # Category / main purpose at item+image group level: majority / first non-empty
    from collections import Counter

    cats = [r.get("category") for r in rows if (r.get("category") or "").strip()]
    category = Counter(cats).most_common(1)[0][0] if cats else None

    purposes = [
        (r.get("main_purpose") or "").strip() or "Unknown"
        for r in rows
    ]
    main_purpose = Counter(purposes).most_common(1)[0][0] if purposes else "Unknown"

    sample = rows[0] if rows else {}
    return {
        "stats": stats,
        "orders": orders,
        "items": rows,
        "category": category,
        "main_purpose": main_purpose,
        "sample_item_id": sample.get("id"),
        "sample_image_url": sample.get("image_url") or sample.get("local_image_path"),
        "item_ids": [r.get("id") for r in rows if r.get("id") is not None],
    }


@app.get("/api/groups/by-item-name")
def group_by_item_name():
    """
    Group line items by identity = order-page name + order image.

    Same title with different order-page images are separate groups.
    Query param `group_key` expands a group; `name` kept as alias for key.
    Expanded payload includes left-panel stats + right-panel order list
    using costs after discount.
    """
    f = common_filters()
    where, params = apply_item_filters(f)
    where_sql = " AND ".join(where)
    name_expr = item_display_expr("i")
    group_expr = item_group_expr("i")
    limit = min(int(request.args.get("limit") or 80), 300)
    offset = max(int(request.args.get("offset") or 0), 0)
    expand = (request.args.get("group_key") or request.args.get("name") or "").strip()
    sort = (request.args.get("sort") or "date_desc").strip()

    order_sql = {
        "count_desc": "item_count DESC, name COLLATE NOCASE ASC",
        "count_asc": "item_count ASC, name COLLATE NOCASE ASC",
        "spend_desc": "line_total_sum DESC, name COLLATE NOCASE ASC",
        "spend_asc": "line_total_sum ASC, name COLLATE NOCASE ASC",
        "name_asc": "name COLLATE NOCASE ASC",
        "name_desc": "name COLLATE NOCASE DESC",
        "date_desc": "last_date DESC, name COLLATE NOCASE ASC",
        "date_asc": "first_date ASC, name COLLATE NOCASE ASC",
        "image": "MAX(i.image_id) IS NULL, MAX(i.image_id), MAX(i.image_key), last_date DESC",
    }.get(sort, "last_date DESC, name COLLATE NOCASE ASC")

    conn = get_db()
    if expand:
        items = rows_to_dicts(
            conn.execute(
                f"""
                SELECT i.*, o.order_date, o.status AS order_status, o.store AS order_store,
                       o.order_total, o.subtotal_est, o.discount_est,
                       o.detail_url AS order_detail_url,
                       o.refund_amount_total, {name_expr} AS effective_name,
                       {group_expr} AS group_key_eff
                FROM items i
                JOIN orders o ON o.order_id = i.order_id
                WHERE {where_sql} AND {group_expr} = ?
                ORDER BY o.order_date ASC, i.id ASC
                """,
                params + [expand],
            ).fetchall()
        )
        label = items[0]["effective_name"] if items else expand
        if not items and expand:
            alt = conn.execute(
                f"""
                SELECT {group_expr} AS g
                FROM items i
                JOIN orders o ON o.order_id = i.order_id
                WHERE i.group_key = ? OR ('img:' || i.image_id) = ?
                LIMIT 1
                """,
                (expand, expand),
            ).fetchone()
            if alt and alt["g"] and alt["g"] != expand:
                items = rows_to_dicts(
                    conn.execute(
                        f"""
                        SELECT i.*, o.order_date, o.status AS order_status, o.store AS order_store,
                               o.order_total, o.subtotal_est, o.discount_est,
                               o.detail_url AS order_detail_url,
                               o.refund_amount_total, {name_expr} AS effective_name,
                               {group_expr} AS group_key_eff
                        FROM items i
                        JOIN orders o ON o.order_id = i.order_id
                        WHERE {where_sql} AND {group_expr} = ?
                        ORDER BY o.order_date ASC, i.id ASC
                        """,
                        params + [alt["g"]],
                    ).fetchall()
                )
                expand = alt["g"]
                label = items[0]["effective_name"] if items else expand
        detail = build_group_detail(items)
        pictures = pictures_in_group(items, expand)
        item_ids = [int(it["id"]) for it in items if it.get("id")]
        tags = tags_for_items(conn, item_ids)
        known_tags = all_tag_names(conn)
        amounts = order_price_amounts([o.get("order_id") for o in detail.get("orders") or []])
        for order in detail.get("orders") or []:
            extra = amounts.get(order.get("order_id")) or {}
            order["discount_total"] = extra.get("discount_total")
            order["subtotal_amount"] = extra.get("subtotal_amount")
        conn.close()
        return jsonify(
            {
                "group_key": expand,
                "name": label,
                "count": len(items),
                "pictures": pictures,
                "tags": tags,
                "known_tags": known_tags,
                **detail,
            }
        )

    total = conn.execute(
        f"""
        SELECT COUNT(*) c FROM (
            SELECT 1
            FROM items i
            JOIN orders o ON o.order_id = i.order_id
            WHERE {where_sql}
            GROUP BY {group_expr}
        )
        """,
        params,
    ).fetchone()["c"]

    # Paid line cost after discount (prefer line_total)
    paid_line = (
        "COALESCE(i.line_total, i.unit_price * COALESCE(i.qty, 1))"
    )
    unit_paid = f"(({paid_line}) * 1.0 / COALESCE(i.qty, 1))"
    groups = rows_to_dicts(
        conn.execute(
            f"""
            SELECT {group_expr} AS group_key,
                   {name_expr} AS name,
                   MAX(i.order_title) AS order_title,
                   MAX(i.image_key) AS image_key,
                   COUNT(*) AS item_count,
                   COUNT(DISTINCT i.order_id) AS order_count,
                   ROUND(COALESCE(SUM({paid_line}),0),2) AS line_total_sum,
                   ROUND(COALESCE(SUM({paid_line}),0),2) AS total_cost,
                   ROUND(COALESCE(SUM(COALESCE(i.qty,1)),0),2) AS total_qty,
                   ROUND(
                     COALESCE(SUM({paid_line}),0) * 1.0
                     / NULLIF(SUM(COALESCE(i.qty,1)), 0),
                   2) AS average_cost,
                   ROUND(
                     COALESCE(SUM({paid_line}),0) * 1.0
                     / NULLIF(COUNT(*), 0),
                   2) AS average_line_cost,
                   ROUND(MIN({unit_paid}),2) AS lowest,
                   ROUND(MAX({unit_paid}),2) AS highest,
                   ROUND(COALESCE(SUM(i.unit_price * COALESCE(i.qty,1)),0),2) AS qty_value,
                   MIN(o.order_date) AS first_date,
                   MAX(o.order_date) AS last_date,
                   COALESCE(MAX(CASE WHEN i.image_id IS NOT NULL THEN i.id END), MAX(i.id)) AS sample_item_id,
                   MAX(i.image_url) AS sample_image_url,
                   MAX(i.image_url_downloaded) AS sample_image_url_downloaded,
                   MAX(i.category) AS sample_category,
                   MAX(COALESCE(NULLIF(TRIM(i.main_purpose), ''), 'Unknown')) AS sample_main_purpose,
                   MAX(i.product_id) AS sample_product_id,
                   MAX(i.product_url) AS sample_product_url
            FROM items i
            JOIN orders o ON o.order_id = i.order_id
            WHERE {where_sql}
            GROUP BY {group_expr}
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()
    )
    # first_price / last_price by order date (per group on this page)
    for g in groups:
        gk = g["group_key"]
        priced = conn.execute(
            f"""
            SELECT o.order_id, o.order_date, o.order_total,
                   SUM(COALESCE(i.qty, 1)) AS qty
            FROM items i
            JOIN orders o ON o.order_id = i.order_id
            WHERE {where_sql} AND {group_expr} = ?
            GROUP BY o.order_id
            ORDER BY o.order_date ASC
            """,
            params + [gk],
        ).fetchall()
        if priced:
            first = priced[0]
            last = priced[-1]
            qty_sum = sum((_to_float(row["qty"]) or 0) for row in priced)
            total_orders = sum(
                v for row in priced if (v := _to_float(row["order_total"])) is not None
            )
            g["first_date"] = first["order_date"] or g.get("first_date")
            g["last_date"] = last["order_date"] or g.get("last_date")
            g["first_price"] = (
                round(float(first["order_total"]) / float(first["qty"]), 2)
                if first["order_total"] is not None and first["qty"]
                else None
            )
            g["last_price"] = (
                round(float(last["order_total"]) / float(last["qty"]), 2)
                if last["order_total"] is not None and last["qty"]
                else None
            )
            if qty_sum:
                g["average_cost"] = round(total_orders / qty_sum, 2)
        else:
            g["first_price"] = None
            g["last_price"] = None
    conn.close()
    return jsonify(
        {
            "total": total,
            "limit": limit,
            "offset": offset,
            "groups": groups,
            "identity_rule": "same_main_image",
        }
    )


@app.get("/api/groups/by-item-name/keys")
def group_by_item_name_keys():
    """All group keys matching filters (for full item prev/next navigation)."""
    f = common_filters()
    where, params = apply_item_filters(f)
    where_sql = " AND ".join(where)
    name_expr = item_display_expr("i")
    group_expr = item_group_expr("i")
    sort = (request.args.get("sort") or "date_desc").strip()
    order_sql = {
        "count_desc": "item_count DESC, name COLLATE NOCASE ASC",
        "count_asc": "item_count ASC, name COLLATE NOCASE ASC",
        "spend_desc": "line_total_sum DESC, name COLLATE NOCASE ASC",
        "spend_asc": "line_total_sum ASC, name COLLATE NOCASE ASC",
        "name_asc": "name COLLATE NOCASE ASC",
        "name_desc": "name COLLATE NOCASE DESC",
        "date_desc": "last_date DESC, name COLLATE NOCASE ASC",
        "date_asc": "first_date ASC, name COLLATE NOCASE ASC",
        "image": "MAX(i.image_id) IS NULL, MAX(i.image_id), MAX(i.image_key), last_date DESC",
    }.get(sort, "last_date DESC, name COLLATE NOCASE ASC")

    conn = get_db()
    rows = rows_to_dicts(
        conn.execute(
            f"""
            SELECT {group_expr} AS group_key,
                   {name_expr} AS name,
                   COUNT(*) AS item_count,
                   ROUND(COALESCE(SUM(COALESCE(i.line_total, i.unit_price * COALESCE(i.qty,1))),0),2)
                     AS line_total_sum,
                   MIN(o.order_date) AS first_date,
                   MAX(o.order_date) AS last_date
            FROM items i
            JOIN orders o ON o.order_id = i.order_id
            WHERE {where_sql}
            GROUP BY {group_expr}
            ORDER BY {order_sql}
            """,
            params,
        ).fetchall()
    )
    conn.close()
    return jsonify(
        {
            "total": len(rows),
            "keys": [
                {"key": r["group_key"], "label": r["name"] or r["group_key"]}
                for r in rows
            ],
        }
    )


@app.get("/api/actions/status")
def actions_status():
    from actions import get_status, read_log_tail

    st = get_status()
    st["log_tail"] = read_log_tail(50)
    return jsonify(st)


@app.post("/api/actions/run")
def actions_run():
    """
    Start a background scrape/refresh job.

    body.action:
      scrape_orders | scrape_orders_all | scrape_refunds | scrape_refunds_all
      | refresh_order | refresh_images | refresh_refunds
    body.order_id: required for refresh_order
    body.max_pages: optional for scrape_orders
    body.days: optional recent window for orders/refunds (default 30)
    body.auto_login: optional bool
    """
    from actions import get_status, start_job

    data = request.get_json(force=True, silent=True) or {}
    action = (data.get("action") or "").strip()
    order_id = (data.get("order_id") or "").strip()
    auto_login = bool(data.get("auto_login"))
    max_pages = data.get("max_pages")

    if action in ("scrape_orders", "scrape_orders_recent"):
        # DEFAULT: past month only
        args = ["sync_mcp.py", "--recent"]
        days = data.get("days", 30)
        try:
            args += ["--days", str(int(days))]
        except (TypeError, ValueError):
            args += ["--days", "30"]
            days = 30
        if data.get("no_login_wait"):
            args.append("--no-login-wait")
        if max_pages is not None:
            try:
                args += ["--max-pages", str(int(max_pages))]
            except (TypeError, ValueError):
                return jsonify({"error": "invalid max_pages"}), 400
        return jsonify(
            start_job(
                "scrape_orders",
                args,
                f"Syncing past {days} day(s) via aliexpress-mcp...",
            )
        )

    if action == "scrape_orders_all":
        args = ["sync_mcp.py", "--all"]
        if data.get("no_login_wait"):
            args.append("--no-login-wait")
        if max_pages is not None:
            try:
                args += ["--max-pages", str(int(max_pages))]
            except (TypeError, ValueError):
                return jsonify({"error": "invalid max_pages"}), 400
        return jsonify(
            start_job(
                action,
                args,
                "Full order sync via aliexpress-mcp...",
            )
        )

    if action in ("scrape_refunds", "scrape_refunds_recent"):
        # DEFAULT: past month only
        args = ["sync_mcp.py", "--refunds", "--recent"]
        days = data.get("days", 30)
        try:
            args += ["--days", str(int(days))]
        except (TypeError, ValueError):
            args += ["--days", "30"]
            days = 30
        if auto_login:
            args.append("--auto-login")
        return jsonify(
            start_job(
                "scrape_refunds",
                args,
                f"Syncing refunds from past {days} day(s) via aliexpress-mcp...",
            )
        )

    if action == "scrape_refunds_all":
        args = ["sync_mcp.py", "--refunds", "--all"]
        if auto_login:
            args.append("--auto-login")
        return jsonify(
            start_job(
                action,
                args,
                "Full refund sync via aliexpress-mcp...",
            )
        )

    if action == "refresh_order":
        if not order_id:
            return jsonify({"error": "order_id required"}), 400
        # Re-pull order detail images (+ product thumbs) for one order
        args = ["enrich_order_images.py", "--order-id", order_id]
        if auto_login:
            args.append("--auto-login")
        return jsonify(
            start_job(
                action,
                args,
                f"Refreshing order {order_id} from AliExpress detail page...",
            )
        )

    if action == "refresh_images":
        args = ["enrich_order_images.py"]
        if order_id:
            args += ["--order-id", order_id]
        elif data.get("max_orders") is not None:
            args += ["--max-orders", str(int(data.get("max_orders")))]
        if auto_login:
            args.append("--auto-login")
        if data.get("all"):
            args.append("--all")
        return jsonify(
            start_job(
                action,
                args,
                "Refreshing order images from AliExpress...",
            )
        )

    if action == "refresh_refunds":
        args = ["sync_mcp.py", "--refunds", "--all"]
        if auto_login:
            args.append("--auto-login")
        return jsonify(
            start_job(
                action,
                args,
                "Full refund sync via aliexpress-mcp...",
            )
        )

    return jsonify(
        {
            "error": "unknown action",
            "allowed": [
                "scrape_orders",
                "scrape_orders_recent",
                "scrape_orders_all",
                "scrape_refunds",
                "scrape_refunds_recent",
                "scrape_refunds_all",
                "refresh_order",
                "refresh_images",
                "refresh_refunds",
            ],
            "status": get_status(),
        }
    ), 400


@app.get("/api/groups/by-order")
def group_by_order():
    f = common_filters()
    where = ["1=1"]
    params: list = []
    o = "o"
    if f["q"]:
        where.append(
            f"""(
            {o}.order_id LIKE ? OR IFNULL({o}.store,'') LIKE ? OR IFNULL({o}.status,'') LIKE ?
            OR EXISTS (
              SELECT 1 FROM items i WHERE i.order_id={o}.order_id
                AND (IFNULL(i.title,'') LIKE ? OR IFNULL(i.display_name,'') LIKE ? OR IFNULL(i.product_id,'') LIKE ?)
            )
            )"""
        )
        like = f"%{f['q']}%"
        params.extend([like, like, like, like, like, like])
    if f["status"]:
        where.append(f"IFNULL({o}.status,'') = ?")
        params.append(f["status"])
    if f["category"]:
        where.append(
            f"EXISTS (SELECT 1 FROM items i WHERE i.order_id={o}.order_id AND i.category=?)"
        )
        params.append(f["category"])
    if f.get("main_purpose"):
        where.append(
            f"""EXISTS (
              SELECT 1 FROM items i
              WHERE i.order_id={o}.order_id
                AND COALESCE(NULLIF(TRIM(i.main_purpose),''), 'Unknown') = ?
            )"""
        )
        params.append(f["main_purpose"])
    if f["date_from"]:
        where.append(f"{o}.order_date >= ?")
        params.append(f["date_from"])
    if f["date_to"]:
        where.append(f"{o}.order_date <= ?")
        params.append(f["date_to"])
    if f["has_refund"] == "1":
        where.append(
            f"(COALESCE({o}.refund_amount_total,0) > 0 OR EXISTS (SELECT 1 FROM refunds r WHERE r.order_id={o}.order_id))"
        )
    elif f["has_refund"] == "0":
        where.append(
            f"(COALESCE({o}.refund_amount_total,0)=0 AND NOT EXISTS (SELECT 1 FROM refunds r WHERE r.order_id={o}.order_id))"
        )

    sort = (request.args.get("sort") or "date_desc").strip()
    order_sql = {
        "date_desc": "o.order_date DESC, o.order_id DESC",
        "date_asc": "o.order_date ASC, o.order_id ASC",
        "image": (
            "(SELECT MIN(i2.image_id) FROM items i2 WHERE i2.order_id=o.order_id) IS NULL, "
            "(SELECT MIN(i2.image_id) FROM items i2 WHERE i2.order_id=o.order_id), "
            "o.order_date DESC"
        ),
        "total_desc": "o.order_total DESC",
        "total_asc": "o.order_total ASC",
        "items_desc": "o.item_count DESC",
        "refund_desc": "COALESCE(o.refund_amount_total,0) DESC",
    }.get(sort, "o.order_date DESC, o.order_id DESC")

    limit = min(int(request.args.get("limit") or 80), 300)
    offset = max(int(request.args.get("offset") or 0), 0)
    where_sql = " AND ".join(where)
    conn = get_db()
    total = conn.execute(
        f"SELECT COUNT(*) c FROM orders o WHERE {where_sql}", params
    ).fetchone()["c"]
    orders = rows_to_dicts(
        conn.execute(
            f"""
            SELECT o.*,
              (SELECT GROUP_CONCAT(DISTINCT category)
               FROM items i WHERE i.order_id=o.order_id) AS categories,
              (SELECT COUNT(*) FROM refunds r WHERE r.order_id=o.order_id) AS refund_count
            FROM orders o
            WHERE {where_sql}
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()
    )
    conn.close()
    return jsonify({"total": total, "limit": limit, "offset": offset, "orders": orders})


@app.get("/api/groups/by-period")
def group_by_period():
    grain = (request.args.get("grain") or "month").strip().lower()
    if grain not in ("month", "year"):
        grain = "month"
    f = common_filters()
    where, params = apply_item_filters(f)
    where_sql = " AND ".join(where)
    period_expr = (
        "substr(o.order_date, 1, 4)" if grain == "year" else "substr(o.order_date, 1, 7)"
    )

    conn = get_db()
    groups = rows_to_dicts(
        conn.execute(
            f"""
            SELECT {period_expr} AS period,
                   COUNT(DISTINCT o.order_id) AS order_count,
                   COUNT(*) AS item_count,
                   ROUND(COALESCE(SUM(DISTINCT o.order_total),0),2) AS spend_naive,
                   ROUND(COALESCE(SUM(i.line_total),0),2) AS line_total_sum
            FROM items i
            JOIN orders o ON o.order_id = i.order_id
            WHERE {where_sql}
              AND o.order_date IS NOT NULL AND o.order_date != ''
            GROUP BY period
            HAVING period IS NOT NULL AND period != ''
            ORDER BY period DESC
            """,
            params,
        ).fetchall()
    )

    # Accurate order spend per period (order-level, not item-duplicated)
    o_where = ["o.order_date IS NOT NULL", "o.order_date != ''"]
    o_params: list = []
    if f["status"]:
        o_where.append("IFNULL(o.status,'') = ?")
        o_params.append(f["status"])
    if f["date_from"]:
        o_where.append("o.order_date >= ?")
        o_params.append(f["date_from"])
    if f["date_to"]:
        o_where.append("o.order_date <= ?")
        o_params.append(f["date_to"])
    if f["category"]:
        o_where.append(
            "EXISTS (SELECT 1 FROM items i WHERE i.order_id=o.order_id AND i.category=?)"
        )
        o_params.append(f["category"])
    if f.get("main_purpose"):
        o_where.append(
            """EXISTS (
              SELECT 1 FROM items i
              WHERE i.order_id=o.order_id
                AND COALESCE(NULLIF(TRIM(i.main_purpose),''), 'Unknown') = ?
            )"""
        )
        o_params.append(f["main_purpose"])
    if f["q"]:
        o_where.append(
            """(
            o.order_id LIKE ? OR IFNULL(o.store,'') LIKE ?
            OR EXISTS (SELECT 1 FROM items i WHERE i.order_id=o.order_id
              AND (IFNULL(i.title,'') LIKE ? OR IFNULL(i.display_name,'') LIKE ?))
            )"""
        )
        like = f"%{f['q']}%"
        o_params.extend([like, like, like, like])
    o_sql = " AND ".join(o_where)
    spend_rows = {
        r["period"]: r
        for r in rows_to_dicts(
            conn.execute(
                f"""
                SELECT {period_expr} AS period,
                       COUNT(*) AS order_count,
                       ROUND(COALESCE(SUM(o.order_total),0),2) AS spend,
                       ROUND(COALESCE(SUM(o.refund_amount_total),0),2) AS refund_total
                FROM orders o
                WHERE {o_sql}
                GROUP BY period
                HAVING period IS NOT NULL AND period != ''
                """,
                o_params,
            ).fetchall()
        )
    }

    period = (request.args.get("period") or "").strip()
    detail = None
    if period:
        detail_orders = rows_to_dicts(
            conn.execute(
                f"""
                SELECT o.*,
                  (SELECT COUNT(*) FROM items i WHERE i.order_id=o.order_id) AS item_count_live,
                  (SELECT COUNT(*) FROM refunds r WHERE r.order_id=o.order_id) AS refund_count
                FROM orders o
                WHERE {o_sql} AND {period_expr} = ?
                ORDER BY o.order_date DESC, o.order_id DESC
                """,
                o_params + [period],
            ).fetchall()
        )
        detail = {"period": period, "orders": detail_orders}

    refunds_period_expr = (
        "substr(r.created_at, 1, 4)" if grain == "year" else "substr(r.created_at, 1, 7)"
    )
    refund_groups = rows_to_dicts(
        conn.execute(
            f"""
            SELECT {refunds_period_expr} AS period,
                   COUNT(*) AS refund_count,
                   ROUND(COALESCE(SUM(r.refund_amount),0),2) AS refund_amount
            FROM refunds r
            WHERE r.created_at IS NOT NULL AND r.created_at != ''
            GROUP BY period
            HAVING period IS NOT NULL AND period != ''
            ORDER BY period DESC
            """
        ).fetchall()
    )
    conn.close()

    refund_map = {r["period"]: r for r in refund_groups}
    merged = []
    periods = sorted(
        set([g["period"] for g in groups]) | set(spend_rows.keys()) | set(refund_map.keys()),
        reverse=True,
    )
    for per in periods:
        g = next((x for x in groups if x["period"] == per), {})
        s = spend_rows.get(per, {})
        r = refund_map.get(per, {})
        merged.append(
            {
                "period": per,
                "order_count": s.get("order_count") or g.get("order_count") or 0,
                "item_count": g.get("item_count") or 0,
                "spend": s.get("spend") or 0,
                "line_total_sum": g.get("line_total_sum") or 0,
                "refund_count": r.get("refund_count") or 0,
                "refund_amount": r.get("refund_amount") or s.get("refund_total") or 0,
            }
        )

    return jsonify(
        {
            "grain": grain,
            "groups": merged,
            "detail": detail,
        }
    )


@app.get("/api/groups/by-category")
def group_by_category():
    f = common_filters()
    where, params = apply_item_filters(f)
    # Don't force category filter when grouping by category overview
    # (still allow other filters)
    where_sql = " AND ".join(where)
    sort = (request.args.get("sort") or "count_desc").strip()
    order_sql = {
        "count_desc": "item_count DESC",
        "count_asc": "item_count ASC",
        "spend_desc": "line_total_sum DESC",
        "name_asc": "category ASC",
    }.get(sort, "item_count DESC")
    expand = (request.args.get("category_name") or "").strip()

    conn = get_db()
    if expand:
        items = rows_to_dicts(
            conn.execute(
                f"""
                SELECT i.*, o.order_date, o.status AS order_status, o.store AS order_store,
                       o.order_total, o.detail_url AS order_detail_url,
                       {item_display_expr('i')} AS effective_name
                FROM items i
                JOIN orders o ON o.order_id = i.order_id
                WHERE {where_sql} AND i.category = ?
                ORDER BY o.order_date DESC, i.id DESC
                LIMIT 500
                """,
                params + [expand],
            ).fetchall()
        )
        conn.close()
        return jsonify({"category": expand, "items": items, "count": len(items)})

    groups = rows_to_dicts(
        conn.execute(
            f"""
            SELECT COALESCE(NULLIF(TRIM(i.category),''), 'Unknown / Uncategorized') AS category,
                   COUNT(*) AS item_count,
                   COUNT(DISTINCT i.order_id) AS order_count,
                   ROUND(COALESCE(SUM(i.line_total),0),2) AS line_total_sum,
                   SUM(CASE WHEN i.category_method='manual' THEN 1 ELSE 0 END) AS manual_count,
                   SUM(CASE WHEN i.category_method='auto' OR i.category_method IS NULL OR i.category_method='' THEN 1 ELSE 0 END) AS auto_count
            FROM items i
            JOIN orders o ON o.order_id = i.order_id
            WHERE {where_sql}
            GROUP BY category
            ORDER BY {order_sql}
            """,
            params,
        ).fetchall()
    )
    conn.close()
    return jsonify({"groups": groups})


@app.get("/api/orders/<order_id>")
def get_order(order_id: str):
    conn = get_db()
    order = conn.execute(
        "SELECT * FROM orders WHERE order_id=?", (order_id,)
    ).fetchone()
    if not order:
        conn.close()
        return jsonify({"error": "not found"}), 404
    items = rows_to_dicts(
        conn.execute(
            f"""
            SELECT i.*, {item_display_expr('i')} AS effective_name
            FROM items i
            WHERE order_id=?
            ORDER BY COALESCE(item_index, 9999), id
            """,
            (order_id,),
        ).fetchall()
    )
    refunds = rows_to_dicts(
        conn.execute(
            "SELECT * FROM refunds WHERE order_id=? ORDER BY id DESC",
            (order_id,),
        ).fetchall()
    )
    conn.close()
    return jsonify({"order": dict(order), "items": items, "refunds": refunds})


@app.get("/api/items")
def list_items():
    f = common_filters()
    where, params = apply_item_filters(f)
    order_id = (request.args.get("order_id") or "").strip()
    if order_id:
        where.append("i.order_id = ?")
        params.append(order_id)
    sort = (request.args.get("sort") or "date_desc").strip()
    order_sql = {
        "date_desc": "o.order_date DESC, i.order_id DESC, i.item_index ASC",
        "date_asc": "o.order_date ASC, i.order_id ASC, i.item_index ASC",
        "image": "i.image_id IS NULL, i.image_id, i.image_key, o.order_date DESC",
        "price_desc": "i.unit_price DESC",
        "price_asc": "i.unit_price ASC",
        "title_asc": f"{item_display_expr('i')} ASC",
        "category_asc": "i.category ASC, o.order_date DESC",
    }.get(sort, "o.order_date DESC, i.order_id DESC, i.item_index ASC")
    limit = min(int(request.args.get("limit") or 120), 500)
    offset = max(int(request.args.get("offset") or 0), 0)
    where_sql = " AND ".join(where)
    conn = get_db()
    total = conn.execute(
        f"""
        SELECT COUNT(*) c FROM items i
        JOIN orders o ON o.order_id = i.order_id
        WHERE {where_sql}
        """,
        params,
    ).fetchone()["c"]
    items = rows_to_dicts(
        conn.execute(
            f"""
            SELECT i.*,
                   o.order_date, o.status AS order_status, o.store AS order_store,
                   o.order_total, o.detail_url AS order_detail_url,
                   o.refund_amount_total,
                   {item_display_expr('i')} AS effective_name
            FROM items i
            JOIN orders o ON o.order_id = i.order_id
            WHERE {where_sql}
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()
    )
    conn.close()
    return jsonify({"total": total, "limit": limit, "offset": offset, "items": items})


def _snapshot_original(conn, table: str, pk_col: str, pk_val, field: str, current):
    """On first edit, store current value into {field}_original if empty."""
    orig_col = f"{field}_original"
    row = conn.execute(
        f"SELECT {field}, {orig_col} FROM {table} WHERE {pk_col}=?",
        (pk_val,),
    ).fetchone()
    if not row:
        return
    if row[orig_col] is None and row[field] is not None:
        conn.execute(
            f"UPDATE {table} SET {orig_col}=? WHERE {pk_col}=?",
            (row[field], pk_val),
        )


@app.patch("/api/items/<int:item_id>")
def patch_item(item_id: int):
    data = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    row = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "not found"}), 404
    row = dict(row)

    # Reset amounts to original snapshot
    if data.get("reset") is True or data.get("reset_amounts") is True:
        for field in ("unit_price", "line_total", "qty"):
            orig = row.get(f"{field}_original")
            if orig is not None:
                conn.execute(
                    f"UPDATE items SET {field}=? WHERE id=?",
                    (orig, item_id),
                )
        conn.commit()
        item = dict(
            conn.execute(
                f"""
                SELECT i.*, o.order_date, o.status AS order_status, o.store AS order_store,
                       {item_display_expr('i')} AS effective_name
                FROM items i
                JOIN orders o ON o.order_id = i.order_id
                WHERE i.id=?
                """,
                (item_id,),
            ).fetchone()
        )
        conn.close()
        return jsonify({"ok": True, "reset": True, "item": item})

    updates = []
    params: list = []

    if "category" in data:
        category = (data.get("category") or "").strip()
        if not category:
            conn.close()
            return jsonify({"error": "category empty"}), 400
        final_name = ensure_category(conn, category, user_created=True)
        updates.append("category = ?")
        params.append(final_name)
        updates.append("category_method = 'manual'")

    if "main_purpose" in data:
        from db import ensure_main_purpose

        mp = (data.get("main_purpose") or "").strip() or "Unknown"
        mp = ensure_main_purpose(conn, mp, user_created=True)
        updates.append("main_purpose = ?")
        params.append(mp)

    if "display_name" in data:
        dn = data.get("display_name")
        if dn is not None:
            dn = str(dn).strip()
            updates.append("display_name = ?")
            params.append(dn if dn else None)

    if "title" in data and data.get("title") is not None:
        updates.append("title = ?")
        params.append(str(data.get("title")).strip() or None)

    for field in ("unit_price", "line_total", "qty"):
        if field in data:
            raw = data.get(field)
            if raw is None or raw == "":
                val = None
            else:
                try:
                    val = float(raw) if field != "qty" else int(float(raw))
                except (TypeError, ValueError):
                    conn.close()
                    return jsonify({"error": f"invalid {field}"}), 400
            _snapshot_original(conn, "items", "id", item_id, field, row.get(field))
            updates.append(f"{field} = ?")
            params.append(val)

    if not updates:
        conn.close()
        return jsonify({"error": "no fields to update"}), 400

    params.append(item_id)
    conn.execute(f"UPDATE items SET {', '.join(updates)} WHERE id = ?", params)
    conn.commit()
    item = dict(
        conn.execute(
            f"""
            SELECT i.*, o.order_date, o.status AS order_status, o.store AS order_store,
                   {item_display_expr('i')} AS effective_name
            FROM items i
            JOIN orders o ON o.order_id = i.order_id
            WHERE i.id=?
            """,
            (item_id,),
        ).fetchone()
    )
    conn.close()
    return jsonify({"ok": True, "item": item})


@app.patch("/api/orders/<order_id>")
def patch_order(order_id: str):
    data = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "not found"}), 404
    row = dict(row)

    if data.get("reset") is True or data.get("reset_amounts") is True:
        for field in ("order_total", "subtotal_est", "discount_est"):
            orig = row.get(f"{field}_original")
            if orig is not None:
                conn.execute(
                    f"UPDATE orders SET {field}=? WHERE order_id=?",
                    (orig, order_id),
                )
        conn.commit()
        order = dict(
            conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        )
        conn.close()
        return jsonify({"ok": True, "reset": True, "order": order})

    updates = []
    params: list = []
    for field in ("order_total", "subtotal_est", "discount_est", "status", "store", "notes"):
        if field not in data:
            continue
        raw = data.get(field)
        if field in ("order_total", "subtotal_est", "discount_est"):
            if raw is None or raw == "":
                val = None
            else:
                try:
                    val = float(raw)
                except (TypeError, ValueError):
                    conn.close()
                    return jsonify({"error": f"invalid {field}"}), 400
            _snapshot_original(conn, "orders", "order_id", order_id, field, row.get(field))
        else:
            val = (str(raw).strip() if raw is not None else None) or None
        updates.append(f"{field} = ?")
        params.append(val)

    if not updates:
        conn.close()
        return jsonify({"error": "no fields to update"}), 400
    params.append(order_id)
    conn.execute(f"UPDATE orders SET {', '.join(updates)} WHERE order_id=?", params)
    conn.commit()
    order = dict(
        conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
    )
    conn.close()
    return jsonify({"ok": True, "order": order})


@app.patch("/api/refunds/<int:refund_id>")
def patch_refund(refund_id: int):
    """refund_id here is the table primary key `id`."""
    data = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    row = conn.execute("SELECT * FROM refunds WHERE id=?", (refund_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "not found"}), 404
    row = dict(row)

    if data.get("reset") is True or data.get("reset_amounts") is True:
        orig = row.get("refund_amount_original")
        if orig is not None:
            conn.execute(
                "UPDATE refunds SET refund_amount=? WHERE id=?",
                (orig, refund_id),
            )
        # recompute order refund total
        oid = row.get("order_id")
        if oid:
            conn.execute(
                """
                UPDATE orders SET refund_amount_total = (
                  SELECT ROUND(COALESCE(SUM(refund_amount),0),2) FROM refunds WHERE order_id=?
                ) WHERE order_id=?
                """,
                (oid, oid),
            )
        conn.commit()
        refund = dict(
            conn.execute("SELECT * FROM refunds WHERE id=?", (refund_id,)).fetchone()
        )
        conn.close()
        return jsonify({"ok": True, "reset": True, "refund": refund})

    updates = []
    params: list = []
    if "refund_amount" in data:
        raw = data.get("refund_amount")
        if raw is None or raw == "":
            val = None
        else:
            try:
                val = float(raw)
            except (TypeError, ValueError):
                conn.close()
                return jsonify({"error": "invalid refund_amount"}), 400
        _snapshot_original(
            conn, "refunds", "id", refund_id, "refund_amount", row.get("refund_amount")
        )
        updates.append("refund_amount = ?")
        params.append(val)
    if "status" in data:
        updates.append("status = ?")
        params.append((str(data.get("status") or "").strip() or None))
    if "reason" in data:
        updates.append("reason = ?")
        params.append((str(data.get("reason") or "").strip() or None))

    if not updates:
        conn.close()
        return jsonify({"error": "no fields to update"}), 400
    params.append(refund_id)
    conn.execute(f"UPDATE refunds SET {', '.join(updates)} WHERE id=?", params)
    oid = row.get("order_id")
    if oid and "refund_amount" in data:
        conn.execute(
            """
            UPDATE orders SET refund_amount_total = (
              SELECT ROUND(COALESCE(SUM(refund_amount),0),2) FROM refunds WHERE order_id=?
            ) WHERE order_id=?
            """,
            (oid, oid),
        )
    conn.commit()
    refund = dict(
        conn.execute("SELECT * FROM refunds WHERE id=?", (refund_id,)).fetchone()
    )
    conn.close()
    return jsonify({"ok": True, "refund": refund})


@app.post("/api/items/search-image")
def api_items_search_image():
    """Find purchased items that look like an uploaded or camera photo of the real object."""
    from chatgpt_photo import search_with_chatgpt

    f = request.files.get("image") or request.files.get("file")
    if not f:
        return jsonify({"ok": False, "error": "Choose a photo (camera or file)"}), 400
    data = f.read()
    if not data:
        return jsonify({"ok": False, "error": "Empty image"}), 400
    if len(data) > 12 * 1024 * 1024:
        return jsonify({"ok": False, "error": "Image too large (max 12 MB)"}), 400
    try:
        limit = int(request.form.get("limit") or request.args.get("limit") or 24)
    except (TypeError, ValueError):
        limit = 24
    try:
        result = search_with_chatgpt(data, limit=limit)
        status = 200 if result.get("ok") else 400
        return jsonify(result), status
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "matches": []}), 400


@app.post("/api/items/bulk-category")
def bulk_category():
    data = request.get_json(force=True, silent=True) or {}
    ids = data.get("ids") or []
    category = (data.get("category") or "").strip()
    group_key = (data.get("group_key") or "").strip()
    if not category:
        return jsonify({"error": "category required"}), 400
    if not ids and not group_key:
        return jsonify({"error": "ids or group_key required"}), 400
    conn = get_db()
    final_name = ensure_category(conn, category, user_created=True)
    updated = 0
    if group_key:
        # Category at item+image identity level: all rows sharing group_key
        group_expr = item_group_expr("i")
        cur = conn.execute(
            f"""
            UPDATE items
            SET category=?, category_method='manual'
            WHERE id IN (
              SELECT i.id FROM items i
              WHERE {group_expr} = ?
            )
            """,
            (final_name, group_key),
        )
        updated = cur.rowcount
    else:
        for item_id in ids:
            cur = conn.execute(
                "UPDATE items SET category=?, category_method='manual' WHERE id=?",
                (final_name, int(item_id)),
            )
            updated += cur.rowcount
    conn.commit()
    conn.close()
    return jsonify(
        {
            "ok": True,
            "updated": updated,
            "category": final_name,
            "group_key": group_key or None,
        }
    )


@app.post("/api/items/bulk-purpose")
def bulk_purpose():
    data = request.get_json(force=True, silent=True) or {}
    ids = data.get("ids") or []
    purpose = (data.get("main_purpose") or data.get("purpose") or "").strip()
    group_key = (data.get("group_key") or "").strip()
    if not purpose:
        return jsonify({"error": "main_purpose required"}), 400
    if not ids and not group_key:
        return jsonify({"error": "ids or group_key required"}), 400
    from db import ensure_main_purpose

    conn = get_db()
    final_name = ensure_main_purpose(conn, purpose, user_created=True)
    updated = 0
    if group_key:
        group_expr = item_group_expr("i")
        cur = conn.execute(
            f"""
            UPDATE items
            SET main_purpose=?
            WHERE id IN (
              SELECT i.id FROM items i
              WHERE {group_expr} = ?
            )
            """,
            (final_name, group_key),
        )
        updated = cur.rowcount
    else:
        for item_id in ids:
            cur = conn.execute(
                "UPDATE items SET main_purpose=? WHERE id=?",
                (final_name, int(item_id)),
            )
            updated += cur.rowcount
    conn.commit()
    conn.close()
    return jsonify(
        {
            "ok": True,
            "updated": updated,
            "main_purpose": final_name,
            "group_key": group_key or None,
        }
    )


@app.post("/api/groups/tags")
def api_group_tags():
    """Replace the tag list for every line in an item group."""
    data = request.get_json(force=True, silent=True) or {}
    group_key = (data.get("group_key") or "").strip()
    if not group_key:
        return jsonify({"ok": False, "error": "group_key required"}), 400
    conn = get_db()
    try:
        group_expr = item_group_expr("i")
        ids = [
            int(row["id"])
            for row in conn.execute(
                f"SELECT i.id FROM items i WHERE {group_expr} = ?",
                (group_key,),
            ).fetchall()
        ]
        if not ids:
            return jsonify({"ok": False, "error": "No items in that group"}), 404
        saved = set_item_tags(conn, ids, data.get("tags") or [])
        conn.commit()
        return jsonify({"ok": True, "tags": saved, "updated": len(ids), "group_key": group_key})
    finally:
        conn.close()


@app.post("/api/groups/merge")
def api_merge_groups():
    """
    Merge multiple item identities (name+image) into one.

    Body: { "group_keys": ["a", "b", ...], "target_group_key": "a" optional }
    Target defaults to the first key. Mapping is stored in item_group_merges.
    """
    data = request.get_json(force=True, silent=True) or {}
    keys = data.get("group_keys") or data.get("keys") or []
    if not isinstance(keys, list):
        keys = [keys]
    target = (data.get("target_group_key") or data.get("target") or "").strip() or None
    if len([k for k in keys if k]) < 2:
        return jsonify({"ok": False, "error": "Select at least two items to merge"}), 400
    conn = get_db()
    try:
        result = merge_item_groups(conn, keys, target_group_key=target)
        conn.commit()
        return jsonify(result)
    except ValueError as e:
        conn.rollback()
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        conn.rollback()
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        conn.close()


def picture_identity(item: dict) -> str:
    if item.get("image_id"):
        return f"img:{item['image_id']}"
    key = (item.get("image_key") or "").strip()
    if key:
        return "imgkey:" + key
    raw = (item.get("group_key") or "").strip()
    return raw or f"item:{item.get('id')}"


def pictures_in_group(items: list[dict], group_key: str) -> list[dict]:
    buckets: dict[str, dict] = {}
    for item in items:
        ident = picture_identity(item)
        bucket = buckets.get(ident)
        if bucket is None:
            bucket = {
                "source_key": ident,
                "image_id": item.get("image_id"),
                "sample_item_id": item.get("id"),
                "title": item.get("display_name") or item.get("title") or item.get("order_title") or "",
                "orders": set(),
                "lines": 0,
            }
            buckets[ident] = bucket
        bucket["lines"] += 1
        if item.get("order_id"):
            bucket["orders"].add(item["order_id"])
    pictures = []
    for ident, bucket in buckets.items():
        pictures.append(
            {
                "source_key": ident,
                "image_id": bucket["image_id"],
                "sample_item_id": bucket["sample_item_id"],
                "title": bucket["title"],
                "lines": bucket["lines"],
                "order_count": len(bucket["orders"]),
                "can_unmerge": ident != group_key,
            }
        )
    pictures.sort(key=lambda row: (row["can_unmerge"], row["title"] or ""))
    return pictures


@app.post("/api/groups/unmerge")
def api_unmerge_group():
    """Split one picture out of a merged item group."""
    data = request.get_json(force=True, silent=True) or {}
    group_key = (data.get("group_key") or "").strip()
    source_key = (data.get("source_key") or "").strip()
    if not group_key or not source_key:
        return jsonify({"ok": False, "error": "group_key and source_key required"}), 400
    conn = get_db()
    try:
        result = unmerge_picture(conn, group_key, source_key)
        conn.commit()
        return jsonify(result)
    except ValueError as e:
        conn.rollback()
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        conn.close()


@app.post("/api/items/bulk-display-name")
def bulk_display_name():
    data = request.get_json(force=True, silent=True) or {}
    ids = data.get("ids") or []
    display_name = data.get("display_name")
    if not ids or display_name is None:
        return jsonify({"error": "ids and display_name required"}), 400
    dn = str(display_name).strip() or None
    conn = get_db()
    updated = 0
    for item_id in ids:
        cur = conn.execute(
            "UPDATE items SET display_name=? WHERE id=?",
            (dn, int(item_id)),
        )
        updated += cur.rowcount
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "updated": updated, "display_name": dn})


@app.get("/api/packages")
def list_packages():
    """Open shipments plus cached tracking from the MCP cache."""
    import json

    cache = Path.home() / ".config" / "aliexpress-mcp" / "cache.db"
    by_order: dict[str, list] = {}
    if cache.is_file():
        c = sqlite3.connect(cache)
        c.row_factory = sqlite3.Row
        try:
            cached = c.execute(
                """
                SELECT order_id, tracking_number, carrier, eta_text, eta_start, eta_end,
                       delivered, payload_json, fetched_at
                FROM packages
                """
            ).fetchall()
        finally:
            c.close()
        for row in cached:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except json.JSONDecodeError:
                payload = {}
            events = payload.get("events") or []
            latest = max(events, key=lambda e: e.get("at") or "") if events else {}
            tracking = (row["tracking_number"] or "").strip()
            if tracking.endswith("-pkg"):
                tracking = ""
            by_order.setdefault(row["order_id"], []).append(
                {
                    "tracking_number": tracking or None,
                    "carrier": row["carrier"] or payload.get("carrier") or "",
                    "eta": row["eta_text"] or payload.get("etaText") or "",
                    "delivered": bool(row["delivered"]),
                    "latest_stage": latest.get("stage") or "",
                    "latest_text": latest.get("description") or "",
                    "latest_at": latest.get("at") or "",
                    "latest_at_text": latest.get("atText") or "",
                    "items": [
                        {
                            "title": it.get("title") or "",
                            "count": it.get("count") or 1,
                            "sku": it.get("skuDesc") or "",
                        }
                        for it in (payload.get("items") or [])
                    ],
                    "events": [
                        {
                            "at": e.get("at") or "",
                            "at_text": e.get("atText") or "",
                            "stage": e.get("stage") or "",
                            "description": e.get("description") or "",
                        }
                        for e in events
                    ],
                    "fetched_at": row["fetched_at"],
                }
            )

    conn = get_db()
    try:
        orders = {
            row["order_id"]: row
            for row in conn.execute(
                "SELECT order_id, order_date, status, store FROM orders"
            ).fetchall()
        }
    finally:
        conn.close()

    open_status = {"Awaiting delivery", "Processing"}
    rows = []
    seen = set()
    for order_id, order in orders.items():
        if order["status"] not in open_status and order_id not in by_order:
            continue
        if order["status"] not in open_status and all(p["delivered"] for p in by_order.get(order_id, [])):
            continue
        pkgs = by_order.get(order_id) or [None]
        seen.add(order_id)
        for pkg in pkgs:
            rows.append(_package_view(order, pkg))
    for order_id, pkgs in by_order.items():
        if order_id in seen:
            continue
        order = orders.get(order_id)
        for pkg in pkgs:
            if pkg and not pkg["delivered"]:
                rows.append(_package_view(order, pkg, order_id))
    rows.sort(key=lambda r: (r["latest_at"] or r["order_date"] or ""), reverse=True)
    _attach_places(rows)
    in_transit = sum(1 for r in rows if r["tracking_number"] and not r["delivered"])
    no_tracking = sum(1 for r in rows if not r["tracking_number"])
    return jsonify(
        {
            "packages": rows,
            "total": len(rows),
            "in_transit": in_transit,
            "no_tracking": no_tracking,
        }
    )


def _attach_places(rows: list[dict]) -> None:
    numbers = [r["tracking_number"] for r in rows if r.get("tracking_number")]
    if not numbers:
        return
    conn = get_db()
    try:
        marks = ",".join("?" * len(numbers))
        found = {
            row["tracking_number"]: row
            for row in conn.execute(
                f"""
                SELECT tracking_number, city, state, country
                FROM package_places
                WHERE tracking_number IN ({marks}) AND IFNULL(error, '') = ''
                """,
                numbers,
            ).fetchall()
        }
    finally:
        conn.close()
    for row in rows:
        place = found.get(row.get("tracking_number") or "")
        if not place:
            continue
        parts = [place["city"], place["state"], place["country"]]
        row["place"] = ", ".join(part for part in parts if part)


def _package_view(order, pkg, order_id: str = "") -> dict:
    order = dict(order) if order else {}
    pkg = pkg or {}
    titles = []
    for item in pkg.get("items") or []:
        title = (item.get("title") or "").strip()
        if title:
            count = item.get("count") or 1
            titles.append(f"{title} ×{count}" if count != 1 else title)
    return {
        "order_id": order.get("order_id") or order_id,
        "order_linked": bool(order.get("order_id")),
        "order_date": (order.get("order_date") or "")[:10],
        "status": order.get("status") or "",
        "store": order.get("store") or "",
        "tracking_number": pkg.get("tracking_number"),
        "place": "",
        "carrier": pkg.get("carrier") or "",
        "eta": pkg.get("eta") or "",
        "delivered": bool(pkg.get("delivered")),
        "latest_stage": pkg.get("latest_stage") or ("No tracking yet" if not pkg else ""),
        "latest_text": pkg.get("latest_text") or "",
        "latest_at": pkg.get("latest_at") or "",
        "latest_at_text": pkg.get("latest_at_text") or "",
        "items": titles,
        "events": pkg.get("events") or [],
    }


@app.get("/api/refunds")
def list_refunds():
    q = (request.args.get("q") or "").strip()
    status = (request.args.get("status") or "").strip()
    date_from = (request.args.get("date_from") or "").strip()
    date_to = (request.args.get("date_to") or "").strip()
    limit = min(int(request.args.get("limit") or 100), 500)
    offset = max(int(request.args.get("offset") or 0), 0)

    where = ["1=1"]
    params: list = []
    if q:
        where.append(
            "(IFNULL(r.order_id,'') LIKE ? OR IFNULL(r.refund_id,'') LIKE ? OR IFNULL(r.product_titles,'') LIKE ? OR IFNULL(r.shop,'') LIKE ? OR IFNULL(r.reason,'') LIKE ?)"
        )
        like = f"%{q}%"
        params.extend([like, like, like, like, like])
    if status:
        where.append("IFNULL(r.status,'') LIKE ?")
        params.append(f"%{status}%")
    if date_from:
        where.append("IFNULL(r.created_at,'') >= ?")
        params.append(date_from)
    if date_to:
        where.append("IFNULL(r.created_at,'') <= ?")
        params.append(date_to)

    where_sql = " AND ".join(where)
    conn = get_db()
    total = conn.execute(
        f"SELECT COUNT(*) c FROM refunds r WHERE {where_sql}", params
    ).fetchone()["c"]
    rows = rows_to_dicts(
        conn.execute(
            f"""
            SELECT r.*,
                   CASE WHEN o.order_id IS NULL THEN 0 ELSE 1 END AS order_linked,
                   i.id AS item_id
            FROM refunds r
            LEFT JOIN orders o ON o.order_id = r.order_id
            LEFT JOIN items i ON i.order_line_id = r.trade_order_line_id
            WHERE {where_sql}
            ORDER BY r.created_at DESC, r.id DESC
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()
    )
    sum_amt = conn.execute(
        f"SELECT ROUND(COALESCE(SUM(r.refund_amount),0),2) s FROM refunds r WHERE {where_sql}",
        params,
    ).fetchone()["s"]
    conn.close()
    return jsonify(
        {
            "total": total,
            "limit": limit,
            "offset": offset,
            "sum_amount": sum_amt,
            "refunds": rows,
        }
    )


@app.get("/api/image/<int:item_id>")
def item_image(item_id: int):
    """Serve local picture first; fall back to remote order-page image_url."""
    import urllib.request
    from flask import redirect, Response

    conn = get_db()
    path = None
    url = ""
    try:
        from image_index import resolve_item_file

        path = resolve_item_file(conn, item_id)
        row = conn.execute("SELECT image_url FROM items WHERE id=?", (item_id,)).fetchone()
        if row:
            url = (row["image_url"] or "").strip()
    finally:
        conn.close()
    if path:
        mime = mimetypes.guess_type(str(path))[0] or "image/jpeg"
        return send_file(path, mimetype=mime)

    # Remote fallback. Proxy it: a redirect is blocked when the page is on the LAN.
    if url:
        if url.startswith("//"):
            url = "https:" + url
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Referer": "https://www.aliexpress.com/",
                    "Accept": "image/jpeg,image/png,image/webp,image/*,*/*;q=0.8",
                },
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read()
                mime = resp.headers.get("Content-Type") or "image/jpeg"
            return Response(data, mimetype=mime.split(";")[0])
        except Exception:
            abort(404)
    abort(404)


@app.get("/media/<path:subpath>")
def media(subpath: str):
    """Serve files under MEDIA_ROOT (default: the data directory)."""
    base = MEDIA_ROOT.resolve()
    target = (MEDIA_ROOT / subpath).resolve()
    if not str(target).startswith(str(base)):
        abort(403)
    if not target.exists() or not target.is_file():
        abort(404)
    mime = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    return send_file(target, mimetype=mime)


def main():
    import config

    # First-run setup: create the local folders, and point to configure.py if
    # no .env exists yet. Defaults are used until then, so the app still starts.
    config.ensure_data_dir()
    config.ensure_media_dirs()
    if not config.is_configured():
        print("No .env found - using defaults (./data, port 5055).")
        print("Run  python configure.py  to choose folders, credentials, and port.")
    conn = get_db()
    n = conn.execute("SELECT COUNT(*) c FROM orders").fetchone()["c"]
    conn.close()
    print(f"DB: {DB_PATH}  ({n} orders)")
    print(f"Pictures: {ORDER_IMAGES_DIR}")
    if n == 0:
        print("DB is empty — scrape with:  py -3.12 scrape_orders.py")
        print("(Wipe once only if needed:  py -3.12 reset_db.py)")
    print(f"Listening on http://{HOST}:{PORT}")
    try:
        from chatgpt_photo import start_background_index
        start_background_index()
    except Exception as exc:  # optional feature; never block startup
        print(f"Photo search indexing not started: {exc}")
    if HOST in ("0.0.0.0", "::"):
        print(f"  Local:   http://127.0.0.1:{PORT}")
        print(f"  Network: http://<this-pc-ip>:{PORT}")
    app.run(host=HOST, port=PORT, debug=False, threaded=True)


if __name__ == "__main__":
    main()
