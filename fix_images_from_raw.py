"""
Re-parse saved order-list HTML under data/scrape_raw/ and fix product pictures.

Use this after the image-extraction bugfix (CSS background-image) without
re-scraping AliExpress.

  py -3.12 fix_images_from_raw.py
  py -3.12 fix_images_from_raw.py --download
"""
from __future__ import annotations

import argparse
from pathlib import Path

from config import DATA_DIR, DB_PATH, ORDER_IMAGES_DIR, ensure_media_dirs
from db import connect, ensure_schema
from item_identity import group_key, image_key
from order_images import is_product_image_url
from scrape_orders import download_item_image, extract_orders_from_html

RAW_DIR = DATA_DIR / "scrape_raw"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--download",
        action="store_true",
        help="Re-download fixed images to F:\\PROJECT STUFF\\ALIEXPRESS\\images\\orders",
    )
    ap.add_argument(
        "--raw-dir",
        type=str,
        default=str(RAW_DIR),
        help="Folder of orders_page_*.html files",
    )
    args = ap.parse_args()

    raw_dir = Path(args.raw_dir)
    if not raw_dir.is_dir():
        raise SystemExit(f"No raw HTML dir: {raw_dir}")

    files = sorted(raw_dir.glob("orders_page_*.html"))
    if not files:
        raise SystemExit(f"No orders_page_*.html in {raw_dir}")

    # order_id -> list of items from latest parse
    by_order: dict[str, list[dict]] = {}
    for fp in files:
        html = fp.read_text(encoding="utf-8", errors="ignore")
        orders = extract_orders_from_html(html)
        for o in orders:
            by_order[o["order_id"]] = o.get("items") or []
        print(f"{fp.name}: {len(orders)} orders")

    ensure_media_dirs()
    conn = connect()
    ensure_schema(conn)

    updated = 0
    downloaded = 0
    skipped_banner = 0
    missing = 0

    for order_id, items in by_order.items():
        # map by product_id / index
        db_items = conn.execute(
            """
            SELECT id, item_index, product_id, image_url, local_image_path, title, order_title
            FROM items WHERE order_id=?
            ORDER BY COALESCE(item_index, 9999), id
            """,
            (order_id,),
        ).fetchall()
        if not db_items:
            continue

        for i, db in enumerate(db_items):
            src = None
            if i < len(items):
                src = items[i]
            # try product_id match
            if items:
                for it in items:
                    if db["product_id"] and it.get("product_id") == db["product_id"]:
                        src = it
                        break
            if not src:
                missing += 1
                continue

            new_url = src.get("image_url")
            if not is_product_image_url(new_url):
                skipped_banner += 1
                continue

            local = db["local_image_path"]
            status = "url_fixed"
            if args.download:
                local, status = download_item_image(
                    order_id,
                    int(db["item_index"] or (i + 1)),
                    new_url,
                    product_id=src.get("product_id") or db["product_id"],
                )
                if status in ("downloaded", "exists") and local:
                    downloaded += 1

            title = db["order_title"] or db["title"] or src.get("order_title") or src.get("title")
            gk = group_key(
                title,
                image_url=new_url,
                local_image_path=local,
                product_id=src.get("product_id") or db["product_id"],
            )
            ik = image_key(new_url, local)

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
                (new_url, local, local, status, gk, ik, db["id"]),
            )
            updated += 1

    conn.commit()
    n_ok = conn.execute(
        """
        SELECT COUNT(*) FROM items
        WHERE local_image_path IS NOT NULL AND local_image_path != ''
        """
    ).fetchone()[0]
    n_url = conn.execute(
        """
        SELECT COUNT(*) FROM items
        WHERE image_url IS NOT NULL AND image_url != ''
          AND image_url NOT LIKE '%272x80%'
        """
    ).fetchone()[0]
    conn.close()

    print()
    print(f"Updated rows:     {updated}")
    print(f"Downloaded/ok:    {downloaded}" if args.download else "Download skipped (pass --download)")
    print(f"Bad/banner skip:  {skipped_banner}")
    print(f"No match:         {missing}")
    print(f"Items with local: {n_ok}")
    print(f"Items with good URL: {n_url}")
    print(f"Pictures folder:  {ORDER_IMAGES_DIR}")
    print(f"DB:               {DB_PATH}")
    print("Restart the app (start.bat) to see pictures.")


if __name__ == "__main__":
    main()
