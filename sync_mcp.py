"""Refresh AliExpress orders via aliexpress-mcp and import them into this app's SQLite.

The page scraper cannot finish AliExpress login reliably. This uses
https://github.com/maxwellmezadre/aliexpress-mcp (MTOP API + saved browser session).
"""
from __future__ import annotations

import json
import os
import subprocess
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path

from config import DATA_DIR, DB_PATH, ensure_data_dir
from db import connect, ensure_category, ensure_schema
from item_identity import group_key, image_key
from image_index import image_for_order_product

# Both are set during initial setup (python configure.py) and stored in .env.
# ALIEXPRESS_BUN: path to the Bun executable (defaults to "bun" on PATH).
# ALIEXPRESS_MCP_DIR: folder of the optional aliexpress-mcp checkout.
_bun_env = os.environ.get("ALIEXPRESS_BUN", "").strip()
BUN = Path(_bun_env).expanduser() if _bun_env else Path(shutil.which("bun") or "bun")
_mcp_env = os.environ.get("ALIEXPRESS_MCP_DIR", "").strip()
REPO = Path(_mcp_env).expanduser() if _mcp_env else Path(__file__).resolve().parent / "aliexpress-mcp"
CLI = [str(BUN), "run", "src/bin.ts"]


def log(msg: str) -> None:
    print(msg, flush=True)


def money_amount(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, dict):
        amount = value.get("amount")
        return float(amount) if amount is not None else None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def run_cli(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.setdefault("DISPLAY", ":0")
    env.setdefault("ALIEXPRESS_BROWSER_CHANNEL", "chromium")
    env["PATH"] = f"{BUN.parent}:{env.get('PATH', '')}"
    log("$ " + " ".join(CLI + args))
    proc = subprocess.run(
        CLI + args,
        cwd=str(REPO),
        env=env,
        text=True,
        capture_output=True,
    )
    if proc.stdout:
        sys.stdout.write(proc.stdout)
        if not proc.stdout.endswith("\n"):
            sys.stdout.write("\n")
    if proc.stderr:
        sys.stderr.write(proc.stderr)
        if not proc.stderr.endswith("\n"):
            sys.stderr.write("\n")
    if check and proc.returncode != 0:
        raise SystemExit(proc.returncode or 1)
    return proc


def parse_json(text: str) -> dict:
    start = text.find("{")
    if start < 0:
        raise SystemExit(f"CLI did not return JSON:\n{text[-500:]}")
    return json.loads(text[start:])


def session_ok() -> bool:
    proc = run_cli(["status", "--json"], check=False)
    if proc.returncode != 0:
        return False
    try:
        data = parse_json(proc.stdout)
    except SystemExit:
        return False
    return bool(data.get("loggedIn"))


def ensure_session(*, wait: bool = True) -> None:
    if session_ok():
        log("AliExpress session already saved.")
        return
    if not wait:
        raise SystemExit("No saved AliExpress session. Log in from the Sync tab.")
    log("No saved session. A browser window will open — finish login there.")
    log("The tool never reads the password. Wait until the window closes.")
    run_cli(["login", "--timeout", "10"])
    if not session_ok():
        raise SystemExit("Login finished but no session was saved. Run login again.")


def fetch_orders(*, since: str | None, full: bool) -> list[dict]:
    sync_args = ["sync", "--full"] if full else ["sync"]
    run_cli(sync_args)
    orders: list[dict] = []
    offset = 0
    limit = 200
    while True:
        args = [
            "orders",
            "--json",
            "--include-unpaid",
            "--limit",
            str(limit),
            "--offset",
            str(offset),
        ]
        if since:
            args += ["--from", since]
        data = parse_json(run_cli(args).stdout)
        batch = data.get("orders") or []
        orders.extend(batch)
        log(f"Cache page offset {offset}: {len(batch)} orders")
        if not data.get("hasMore") or not batch:
            break
        offset += len(batch)
    return orders


def import_orders(orders: list[dict]) -> int:
    ensure_data_dir()
    conn = connect()
    ensure_schema(conn)
    written = 0
    for order in orders:
        oid = str(order.get("orderId") or "").strip()
        if not oid:
            continue
        items = order.get("items") or []
        total = money_amount(order.get("total"))
        conn.execute(
            """
            INSERT INTO orders (
                order_id, order_date, status, store, order_total, subtotal_est, discount_est,
                completeness, detail_url, tracking_url, shipping_address, payment_method,
                item_count, notes, refund_amount_total
            ) VALUES (?, ?, ?, ?, ?, NULL, NULL, 'mcp', ?, NULL, NULL, NULL, ?, NULL, 0)
            ON CONFLICT(order_id) DO UPDATE SET
                order_date=COALESCE(excluded.order_date, orders.order_date),
                status=COALESCE(excluded.status, orders.status),
                store=COALESCE(excluded.store, orders.store),
                order_total=COALESCE(excluded.order_total, orders.order_total),
                item_count=excluded.item_count,
                completeness='mcp'
            """,
            (
                oid,
                order.get("date"),
                order.get("statusText") or order.get("status"),
                order.get("store"),
                total,
                f"https://www.aliexpress.com/p/order/detail.html?orderId={oid}",
                len(items),
            ),
        )
        kept = {
            (row["product_id"] or "", row["order_title"] or row["title"] or ""): row
            for row in conn.execute(
                """
                SELECT product_id, title, order_title, display_name, category,
                       category_method, main_purpose, local_image_path,
                       local_image_by_order_path, image_download_status
                FROM items WHERE order_id=?
                """,
                (oid,),
            ).fetchall()
        }
        conn.execute("DELETE FROM items WHERE order_id=?", (oid,))
        cat = "Unknown / Uncategorized"
        ensure_category(conn, cat, user_created=False)
        for idx, item in enumerate(items, start=1):
            title = item.get("title")
            img = item.get("imageUrl")
            product_id = item.get("productId")
            prev = kept.get((product_id or "", title or ""))
            linked = image_for_order_product(conn, oid, product_id)
            image_id = linked[0] if linked else None
            local_path = linked[1] if linked else (prev["local_image_path"] if prev else None)
            gk = group_key(
                title, image_url=img, product_id=product_id, image_id=image_id
            )
            ik = image_key(img, None)
            cur = conn.execute(
                """
                INSERT INTO items (
                    order_id, item_index, title, order_title, display_name, group_key, image_key,
                    category, category_method, main_purpose, sku_attributes, qty, unit_price, line_total,
                    product_id, product_url, image_url, local_image_path,
                    local_image_by_order_path, image_download_status, source, title_source, image_id,
                    order_line_id
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    oid,
                    idx,
                    title,
                    title,
                    prev["display_name"] if prev else None,
                    gk,
                    ik,
                    (prev["category"] if prev and prev["category"] else cat),
                    (prev["category_method"] if prev and prev["category_method"] else "auto"),
                    (prev["main_purpose"] if prev and prev["main_purpose"] else "Unknown"),
                    item.get("variations"),
                    item.get("quantity"),
                    money_amount(item.get("unitPrice")),
                    money_amount(item.get("lineTotal")),
                    product_id,
                    item.get("productUrl"),
                    img,
                    local_path,
                    prev["local_image_by_order_path"] if prev else None,
                    "indexed" if image_id else (prev["image_download_status"] if prev else None),
                    "aliexpress-mcp",
                    "order_list",
                    image_id,
                    item.get("orderLineId"),
                ),
            )
        written += 1
    conn.commit()
    n_orders = conn.execute("SELECT COUNT(*) c FROM orders").fetchone()["c"]
    n_items = conn.execute("SELECT COUNT(*) c FROM items").fetchone()["c"]
    conn.close()
    log(f"Imported {written} orders from aliexpress-mcp")
    log(f"DB: {DB_PATH}")
    log(f"Orders: {n_orders}")
    log(f"Items: {n_items}")
    return written


def mcp_cache_path() -> Path:
    raw = os.environ.get("ALIEXPRESS_MCP_CACHE", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".config" / "aliexpress-mcp" / "cache.db"


MCP_CACHE = mcp_cache_path()
REFUND_STATUS = {
    1: "All",
    2: "In progress",
    3: "Awaiting returns",
    4: "Complete",
    5: "Cancelled",
}


def refund_status_label(status) -> str:
    if status is None or status == "":
        return ""
    try:
        return REFUND_STATUS.get(int(status), str(status))
    except (TypeError, ValueError):
        return str(status)


def fetch_refunds() -> list[dict]:
    """Refresh the MCP refund cache, then read every line from that cache."""
    run_cli(["refunds", "--refresh", "--limit", "200", "--json"])
    return read_mcp_refunds()


def read_mcp_refunds() -> list[dict]:
    if not MCP_CACHE.is_file():
        raise SystemExit(f"MCP refund cache not found at {MCP_CACHE}")
    import sqlite3

    conn = sqlite3.connect(MCP_CACHE)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM refunds").fetchall()
    conn.close()
    out = []
    for row in rows:
        cents = row["unit_cents"]
        out.append(
            {
                "reverseOrderLineId": row["reverse_order_line_id"],
                "reverseOrderId": row["reverse_order_id"],
                "orderId": row["order_id"],
                "orderLineId": row["order_line_id"],
                "type": row["type"],
                "status": row["status"],
                "createdAt": row["created_at"],
                "store": row["store_name"],
                "title": row["title"],
                "count": row["count"],
                "unitPrice": None if cents is None else cents / 100,
                "currency": row["currency"],
            }
        )
    log(f"MCP refund cache: {len(out)} lines")
    return out


def import_refunds(rows: list[dict], *, since: str | None) -> int:
    ensure_data_dir()
    conn = connect()
    ensure_schema(conn)
    if since is None:
        conn.execute(
            """
            DELETE FROM refunds
            WHERE refund_amount IS NULL
              AND IFNULL(amount_source, 'item_price_not_refund') = 'item_price_not_refund'
              AND IFNULL(trade_order_line_id, '') = ''
            """
        )
    written = 0
    skipped = 0
    for row in rows:
        created = (row.get("createdAt") or "")[:10]
        if since and created and created < since:
            skipped += 1
            continue
        refund_id = str(row.get("reverseOrderLineId") or row.get("reverseOrderId") or "").strip() or None
        order_id = str(row.get("orderId") or "").strip() or None
        status = refund_status_label(row.get("status"))
        created_at = row.get("createdAt") or ""
        price = money_amount(row.get("unitPrice"))
        currency = row.get("currency")
        if isinstance(row.get("unitPrice"), dict):
            currency = currency or row["unitPrice"].get("currency")
        conn.execute(
            """
            INSERT INTO refunds (
                refund_id, order_id, status, refund_amount, currency, reason, shop,
                created_at, product_titles, product_count, item_price, amount_source,
                trade_order_line_id, raw_json
            ) VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, 'item_price_not_refund', ?, ?)
            ON CONFLICT(refund_id, order_id, status, created_at) DO UPDATE SET
                reason=excluded.reason,
                shop=excluded.shop,
                currency=excluded.currency,
                product_titles=excluded.product_titles,
                product_count=excluded.product_count,
                item_price=excluded.item_price,
                trade_order_line_id=excluded.trade_order_line_id,
                amount_source=excluded.amount_source,
                raw_json=excluded.raw_json
            """,
            (
                refund_id,
                order_id,
                status,
                currency,
                row.get("type"),
                row.get("store"),
                created_at,
                row.get("title"),
                row.get("count"),
                price,
                row.get("orderLineId"),
                json.dumps(row, ensure_ascii=False),
            ),
        )
        written += 1
    conn.commit()
    n = conn.execute("SELECT COUNT(*) c FROM refunds").fetchone()["c"]
    conn.close()
    log(f"Imported {written} refunds ({skipped} older than cutoff skipped)")
    log(f"DB refunds: {n}")
    return written


def apply_refund_amounts(path: Path | None = None) -> int:
    """Write detail-API amounts. Does not overwrite an amount the user already set."""
    src = path or (DATA_DIR / "mcp-export" / "refund-amounts.jsonl")
    if not src.is_file():
        log("No refund amount file yet")
        return 0
    conn = connect()
    ensure_schema(conn)
    updated = 0
    for line in src.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        cents = row.get("cents")
        if not isinstance(cents, int) or not row.get("reverseOrderLineId"):
            continue
        amt = round(cents / 100, 2)
        cur = conn.execute(
            """
            UPDATE refunds
            SET refund_amount=?,
                refund_amount_original=COALESCE(refund_amount_original, ?),
                currency=COALESCE(?, currency),
                amount_source='reverse_refund_info'
            WHERE refund_id=? AND refund_amount IS NULL
            """,
            (amt, amt, row.get("currency"), row["reverseOrderLineId"]),
        )
        updated += cur.rowcount
    conn.execute(
        """
        UPDATE orders
        SET refund_amount_total = (
          SELECT ROUND(COALESCE(SUM(refund_amount),0),2)
          FROM refunds WHERE order_id=orders.order_id
        )
        WHERE order_id IN (
          SELECT DISTINCT order_id FROM refunds WHERE refund_amount IS NOT NULL
        )
        """
    )
    conn.commit()
    blank = conn.execute(
        "SELECT COUNT(*) c FROM refunds WHERE refund_amount IS NULL"
    ).fetchone()["c"]
    conn.close()
    log(f"Applied refund amounts: {updated} new, {blank} still blank")
    return updated


def fetch_missing_refund_amounts() -> None:
    script = Path(__file__).resolve().parent / "fetch_refund_amounts.ts"
    if not script.is_file():
        log(f"Amount script missing: {script}")
        return
    env = os.environ.copy()
    env.setdefault("DISPLAY", ":0")
    env.setdefault("ALIEXPRESS_BROWSER_CHANNEL", "chromium")
    env["PATH"] = f"{BUN.parent}:{env.get('PATH', '')}"
    log("Fetching refunded amounts from the detail API (stops if AliExpress blocks)")
    proc = subprocess.run(
        [str(BUN), str(script)],
        cwd=str(REPO),
        env=dict(env, ALIEXPRESS_MCP_DIR=str(REPO), ALIEXPRESS_MCP_CACHE=str(MCP_CACHE),
                 REFUND_AMOUNT_OUT=env.get("REFUND_AMOUNT_OUT", str(DATA_DIR / "mcp-export" / "refund-amounts.jsonl"))),
        text=True,
    )
    if proc.returncode != 0:
        log(f"Amount fetch exited {proc.returncode}")
    apply_refund_amounts()


def refresh_one_place() -> int:
    """Look up one tracking number on ParcelsApp. Their free limit is one new number per hour."""
    import sqlite3

    ensure_data_dir()
    conn = connect()
    ensure_schema(conn)
    cache = sqlite3.connect(MCP_CACHE)
    try:
        numbers = [
            row[0]
            for row in cache.execute(
                """
                SELECT tracking_number
                FROM packages
                WHERE tracking_number NOT LIKE '%-pkg'
                GROUP BY tracking_number
                """
            )
        ]
    finally:
        cache.close()
    known = {
        row["tracking_number"]: row["fetched_at"] or ""
        for row in conn.execute("SELECT tracking_number, fetched_at FROM package_places")
    }
    cutoff = (datetime.now() - timedelta(hours=12)).isoformat(timespec="seconds")
    pending = [n for n in numbers if known.get(n, "") < cutoff]
    if not pending:
        log("No tracking numbers need a ParcelsApp place lookup")
        conn.close()
        return 0
    number = pending[0]
    log(f"ParcelsApp place lookup {number}")
    result = _parcels_track(number)
    state = result.get("state")
    if state == "error" and (result.get("error") or {}).get("code") == "RATE_LIMITED":
        log("ParcelsApp live lookup limit reached. Will try the next hour.")
        conn.close()
        return 0
    city, state_name, country, location = _place_parts(result)
    conn.execute(
        """
        INSERT INTO package_places (tracking_number, city, state, country, location, fetched_at, error)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(tracking_number) DO UPDATE SET
            city=excluded.city, state=excluded.state, country=excluded.country,
            location=excluded.location, fetched_at=excluded.fetched_at, error=excluded.error
        """,
        (
            number,
            city,
            state_name,
            country,
            location,
            datetime.now().isoformat(timespec="seconds"),
            "" if state == "complete" else (result.get("error") or {}).get("message") or state or "",
        ),
    )
    conn.commit()
    conn.close()
    log(f"Saved place for {number}: {', '.join(p for p in (city, state_name, country) if p) or location or 'no location'}")
    return 0


def _parcels_track(number: str) -> dict:
    import time
    import urllib.request

    def call(name: str, arguments: dict, call_id: int) -> dict:
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": call_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        ).encode()
        req = urllib.request.Request(
            "https://parcelsapp.com/mcp",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
        with urllib.request.urlopen(req, timeout=45) as resp:
            payload = json.loads(resp.read().decode())
        return (payload.get("result") or {}).get("structuredContent") or {}

    result = call(
        "track_shipment",
        {"tracking_number": number, "destination_country": "US", "language": "en"},
        1,
    )
    for attempt in range(4):
        if result.get("state") != "pending":
            return result
        time.sleep(int(result.get("retryAfterSeconds") or 8) + 1)
        token = result.get("requestToken")
        if not token:
            return result
        result = call("get_tracking_result", {"request_token": token}, attempt + 2)
    return result


def _place_parts(result: dict) -> tuple[str, str, str, str]:
    events = result.get("events") or []
    location = ""
    for event in events:
        location = (event.get("location") or "").strip()
        if location:
            break
    origin = ((result.get("origin") or {}).get("name") or "").strip()
    parts = [part.strip() for part in location.split(",") if part.strip()]
    city = state = country = ""
    if len(parts) >= 3:
        city, state, country = parts[0], parts[1], parts[-1]
    elif len(parts) == 2:
        city = parts[0]
        if len(parts[1]) == 2 and parts[1].isalpha():
            state = parts[1].upper()
        else:
            country = parts[1]
    elif len(parts) == 1:
        city = parts[0]
        country = origin
    return city, state, country, location


def refresh_tracking() -> None:
    """Refresh status for packages still moving. One chunk, no order or refund calls."""
    log("Refreshing tracking for packages that are still moving")
    run_cli(["sync", "--no-details", "--no-refunds", "--max-requests", "120"])


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="Sync AliExpress orders via aliexpress-mcp")
    scope = ap.add_mutually_exclusive_group()
    scope.add_argument("--recent", action="store_true")
    scope.add_argument("--all", action="store_true")
    ap.add_argument("--refunds", action="store_true", help="Sync refunds instead of orders")
    ap.add_argument("--auto-login", action="store_true", help="Ignored. MCP login does not read .env.")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--place", action="store_true", help="Look up one ParcelsApp city/state/country")
    ap.add_argument("--daily", action="store_true", help="9AM job: past month orders, refunds, then tracking")
    ap.add_argument("--no-login-wait", action="store_true")
    args = ap.parse_args(argv)

    if not (BUN.is_file() or shutil.which(str(BUN))):
        raise SystemExit(
            f"Bun not found ({BUN}). Install Bun or set ALIEXPRESS_BUN in .env (python configure.py)."
        )
    if args.place:
        return refresh_one_place()
    if not REPO.is_dir():
        raise SystemExit(
            f"aliexpress-mcp not found at {REPO}. Set ALIEXPRESS_MCP_DIR in .env (python configure.py)."
        )

    ensure_session(wait=not args.no_login_wait)
    if args.daily:
        since = (datetime.now() - timedelta(days=29)).date().isoformat()
        log(f"Daily sync: orders and refunds from {since}, then tracking")
        import_orders(fetch_orders(since=since, full=False))
        import_refunds(fetch_refunds(), since=since)
        fetch_missing_refund_amounts()
        refresh_tracking()
        return 0
    since = None
    if not args.all:
        since = (datetime.now() - timedelta(days=max(1, args.days) - 1)).date().isoformat()
    if args.refunds:
        log("Importing all refunds" if args.all else f"Importing refunds from {since}")
        import_refunds(fetch_refunds(), since=None if args.all else since)
        fetch_missing_refund_amounts()
        return 0
    if since:
        log(f"Importing orders from {since}")
    else:
        log("Importing the full order history")
    orders = fetch_orders(since=since, full=bool(args.all))
    import_orders(orders)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
