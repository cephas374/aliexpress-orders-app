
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
    """Serve files under MEDIA_ROOT (F:\\PROJECT STUFF\\ALIEXPRESS)."""
    base = MEDIA_ROOT.resolve()
    target = (MEDIA_ROOT / subpath).resolve()
    if not str(target).startswith(str(base)):
        abort(403)
    if not target.exists() or not target.is_file():
        abort(404)
    mime = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    return send_file(target, mimetype=mime)


def main():
    conn = get_db()
    n = conn.execute("SELECT COUNT(*) c FROM orders").fetchone()["c"]
    conn.close()
    print(f"DB: {DB_PATH}  ({n} orders)")
    print(f"Pictures: {ORDER_IMAGES_DIR}")
    if n == 0:
        print("DB is empty — scrape with:  py -3.12 scrape_orders.py")
        print("(Wipe once only if needed:  py -3.12 reset_db.py)")
    print(f"Listening on http://{HOST}:{PORT}")
    from chatgpt_photo import start_background_index
    start_background_index()
    if HOST in ("0.0.0.0", "::"):
        print(f"  Local:   http://127.0.0.1:{PORT}")
        print(f"  Network: http://<this-pc-ip>:{PORT}")
    app.run(host=HOST, port=PORT, debug=False, threaded=True)


if __name__ == "__main__":
    main()
