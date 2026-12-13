"""
Fetch each order DETAIL page and set item pictures from:

  .order-detail-item-content-img

Saves images under:
  F:\\PROJECT STUFF\\ALIEXPRESS\\images\\orders\\<order_id>\\

Usage:
  py -3.12 enrich_order_images.py
  py -3.12 enrich_order_images.py --max-orders 20
  py -3.12 enrich_order_images.py --order-id 8212805324454408
  py -3.12 enrich_order_images.py --auto-login
  enrich_order_images.bat
"""
from __future__ import annotations

import argparse
import re
import time
from datetime import datetime
from pathlib import Path

from browser_session import ensure_on_page, is_login_url, launch_context, resolve_profile_dir
from config import DATA_DIR, DB_PATH, ORDER_IMAGES_DIR, ensure_data_dir, ensure_media_dirs
from db import connect, ensure_schema
from item_identity import group_key, image_key
from order_images import extract_items_from_order_detail_html, is_product_image_url
from scrape_helpers import human_delay, page_delay
from scrape_orders import download_item_image

DETAIL_URL = "https://www.aliexpress.com/p/order/detail.html?orderId={order_id}"
RAW_DIR = DATA_DIR / "scrape_raw" / "order_details"


def log(msg: str) -> None:
    from scrape_helpers import safe_print

    safe_print(msg)


def match_db_item(db_rows: list, detail_item: dict, index: int):
    """Match a detail-page item to a DB row by product_id, then title, then index."""
    pid = (detail_item.get("product_id") or "").strip()
    title = (detail_item.get("title") or detail_item.get("order_title") or "").strip().lower()

    if pid:
        for r in db_rows:
            if (r["product_id"] or "").strip() == pid:
                return r
    if title:
        for r in db_rows:
            t = (r["order_title"] or r["title"] or "").strip().lower()
            if t and (t == title or title in t or t in title):
                return r
    if 0 <= index < len(db_rows):
        return db_rows[index]
    return None


def apply_detail_images(
    conn,
    order_id: str,
    detail_items: list[dict],
    *,
    download: bool = True,
) -> tuple[int, int]:
    """Update DB items for one order. Returns (updated, downloaded)."""
    db_rows = list(
        conn.execute(
            """
            SELECT id, item_index, product_id, title, order_title,
                   image_url, local_image_path
            FROM items
            WHERE order_id=?
            ORDER BY COALESCE(item_index, 9999), id
            """,
            (order_id,),
        ).fetchall()
    )
    if not db_rows:
        return 0, 0

    updated = 0
    downloaded = 0
    used_ids: set[int] = set()

    for i, dit in enumerate(detail_items):
        url = dit.get("image_url")
        if not is_product_image_url(url):
            continue
        row = match_db_item(db_rows, dit, i)
        if not row or row["id"] in used_ids:
            # pick first unused
            row = next((r for r in db_rows if r["id"] not in used_ids), None)
        if not row:
            continue
        used_ids.add(row["id"])

        local = row["local_image_path"]
        status = "detail_url"
        idx = int(row["item_index"] or (i + 1))
        if download:
            local, status = download_item_image(
                order_id,
                idx,
                url,
                product_id=dit.get("product_id") or row["product_id"],
            )
            if status in ("downloaded", "exists") and local:
                downloaded += 1

        title = row["order_title"] or row["title"] or dit.get("title")
        gk = group_key(
            title,
            image_url=url,
            local_image_path=local,
            product_id=dit.get("product_id") or row["product_id"],
        )
        ik = image_key(url, local)
        conn.execute(
            """
            UPDATE items SET
              image_url=?,
              local_image_path=COALESCE(?, local_image_path),
              local_image_by_order_path=COALESCE(?, local_image_by_order_path),
              image_download_status=?,
              group_key=?,
              image_key=?
            WHERE id=?
            """,
            (url, local, local, f"order-detail-item-content-img:{status}", gk, ik, row["id"]),
        )
        updated += 1

    conn.commit()
    return updated, downloaded


def run(
    *,
    max_orders: int | None,
    order_id: str | None,
    auto_login: bool,
    headless: bool,
    profile: str | None,
    skip_existing: bool,
    download: bool,
) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise SystemExit(
            "Install Playwright:\n"
            "  py -3.12 -m pip install playwright\n"
            "  py -3.12 -m playwright install chromium"
        ) from e

    ensure_data_dir()
    ensure_media_dirs()
    RAW_DIR.mkdir(parents=True, exist_ok=True)

    conn = connect()
    ensure_schema(conn)

    if order_id:
        order_ids = [order_id.strip()]
    else:
        sql = """
            SELECT o.order_id
            FROM orders o
            WHERE EXISTS (SELECT 1 FROM items i WHERE i.order_id=o.order_id)
        """
        if skip_existing:
            sql += """
              AND EXISTS (
                SELECT 1 FROM items i
                WHERE i.order_id=o.order_id
                  AND (
                    i.image_download_status IS NULL
                    OR i.image_download_status NOT LIKE 'order-detail-item-content-img:%'
                    OR i.local_image_path IS NULL
                    OR i.local_image_path = ''
                    OR IFNULL(i.image_url,'') LIKE '%272x80%'
                  )
              )
            """
        sql += " ORDER BY o.order_date DESC, o.order_id DESC"
        order_ids = [r[0] for r in conn.execute(sql).fetchall()]
        if max_orders:
            order_ids = order_ids[: max_orders]

    log(f"Orders to enrich: {len(order_ids)}")
    log(f"Pictures -> {ORDER_IMAGES_DIR}")
    log("Image class: .order-detail-item-content-img")
    if not order_ids:
        conn.close()
        log("Nothing to do.")
        return

    profile_dir = resolve_profile_dir(profile)
    total_upd = total_dl = 0

    with sync_playwright() as p:
        context, page = launch_context(p, profile_dir=profile_dir, headless=headless)

        # Establish session via first detail URL (or login)
        first_url = DETAIL_URL.format(order_id=order_ids[0])
        ok = ensure_on_page(
            page,
            first_url,
            markers=["order", "item", "total", "qty", "quantity", "store"],
            html_markers=[
                "order-detail-item-content-img",
                "order-detail",
                "orderId",
            ],
            auto_login=auto_login,
            timeout_sec=900,
            description="order detail (logged in)",
        )
        if not ok or is_login_url(page.url):
            context.close()
            conn.close()
            raise SystemExit(
                "Login required. Sign in in the browser, then re-run:\n"
                "  py -3.12 enrich_order_images.py"
            )

        for n, oid in enumerate(order_ids, start=1):
            url = DETAIL_URL.format(order_id=oid)
            log(f"[{n}/{len(order_ids)}] {oid}")
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=90000)
            except Exception as e:
                log(f"  goto failed: {e}")
                page_delay()
                continue

            # wait for detail image nodes
            try:
                page.wait_for_selector(
                    ".order-detail-item-content-img, [class*='order-detail-item-content-img']",
                    timeout=20000,
                )
            except Exception:
                # scroll to trigger lazy content
                try:
                    page.mouse.wheel(0, 1200)
                    human_delay(1.0, 2.0)
                except Exception:
                    pass

            human_delay(1.0, 2.5)
            html = page.content()
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            raw_path = RAW_DIR / f"detail_{oid}_{stamp}.html"
            raw_path.write_text(html, encoding="utf-8")

            if is_login_url(page.url) or "login" in html[:2000].lower():
                log("  hit login wall - stop and re-run after signing in")
                break

            detail_items = extract_items_from_order_detail_html(html)
            n_img = sum(1 for d in detail_items if d.get("image_url"))
            log(f"  detail items={len(detail_items)} with images={n_img}")
            if not detail_items:
                # save screenshot for debug
                try:
                    page.screenshot(
                        path=str(RAW_DIR / f"detail_{oid}_empty.png"), full_page=False
                    )
                except Exception:
                    pass
                page_delay()
                continue

            upd, dl = apply_detail_images(
                conn, oid, detail_items, download=download
            )
            total_upd += upd
            total_dl += dl
            log(f"  updated={upd} downloaded={dl}")
            page_delay()

        context.close()

    conn.close()
    log("")
    log(f"Done. Updated item rows: {total_upd}, downloads/exists: {total_dl}")
    log(f"DB: {DB_PATH}")
    log(f"Pictures: {ORDER_IMAGES_DIR}")
    log("Restart start.bat to refresh the UI.")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Enrich item pictures from order detail .order-detail-item-content-img"
    )
    ap.add_argument("--max-orders", type=int, default=None)
    ap.add_argument("--order-id", type=str, default="")
    ap.add_argument("--auto-login", action="store_true")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--profile", type=str, default="")
    ap.add_argument(
        "--all",
        action="store_true",
        help="Process all orders (default skips ones already enriched from detail)",
    )
    ap.add_argument(
        "--no-download",
        action="store_true",
        help="Only set image_url in DB; do not download files",
    )
    args = ap.parse_args(argv)

    run(
        max_orders=args.max_orders,
        order_id=args.order_id or None,
        auto_login=args.auto_login,
        headless=args.headless,
        profile=args.profile or None,
        skip_existing=not args.all and not args.order_id,
        download=not args.no_download,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
