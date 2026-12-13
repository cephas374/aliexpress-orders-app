"""
Slow AliExpress **order list** scraper - writes only to this app's SQLite.

Ignores all historical CSVs / Downloads exports. You run it yourself.

Rules:
  - Item names come from the **order page** (list cards).
  - group_key = order title + order image (same name, different image = separate).
  - Human-like delays between pages / actions (anti-bot).
  - Credentials optional via env; default is **manual login** in the browser.

Usage:
  py -3.12 scrape_orders.py                 # DEFAULT: past month + still-open orders
  py -3.12 scrape_orders.py --all           # entire order list refresh
  py -3.12 scrape_orders.py --days 14       # custom recent window (days)
  py -3.12 scrape_orders.py --max-pages 5   # test on a few pages
  py -3.12 scrape_orders.py --no-login-wait # use saved profile cookies

  # Wipe once only (separate command — not the normal scrape):
  py -3.12 reset_db.py
  py -3.12 scrape_orders.py --reset-db

Pictures are saved under:
  F:\\PROJECT STUFF\\ALIEXPRESS\\images\\orders\\<order_id>\\

Env (optional):
  ALIEXPRESS_EMAIL / ALIEXPRESS_PASSWORD  — auto-fill only; CAPTCHA still manual
  ALIEXPRESS_MEDIA_ROOT                   — default F:\\PROJECT STUFF\\ALIEXPRESS
  ALIEXPRESS_SCRAPE_DELAY_MIN / MAX
  ALIEXPRESS_SCRAPE_PAGE_DELAY_MIN / MAX
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from config import (
    ALIEXPRESS_EMAIL,
    ALIEXPRESS_PASSWORD,
    DB_PATH,
    DATA_DIR,
    MEDIA_ROOT,
    ORDER_IMAGES_DIR,
    ensure_data_dir,
    ensure_media_dirs,
)
from db import connect, ensure_category, ensure_schema
from item_identity import group_key, image_key, pick_order_page_title
from order_images import extract_product_image_url, is_product_image_url
from scrape_helpers import human_delay, page_delay

ORDER_LIST_URL = "https://www.aliexpress.com/p/order/index.html"
LOGIN_URL = "https://www.aliexpress.com/p/ug-login-page/login.html"
PROFILE_DIR = DATA_DIR / "_pw_orders_profile"
RAW_DIR = DATA_DIR / "scrape_raw"


def log(msg: str) -> None:
    # Always use ASCII-safe printer (Windows action log is often cp1252)
    try:
        from scrape_helpers import safe_print

        safe_print(msg)
    except Exception:
        try:
            print(str(msg).encode("ascii", errors="replace").decode("ascii"), flush=True)
        except Exception:
            pass


def parse_money(text: str | None) -> float | None:
    if not text:
        return None
    cleaned = re.sub(r"\s+", "", str(text)).replace(",", "")
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)", cleaned)
    return float(m.group(1)) if m else None


def money_from_el(el) -> float | None:
    if not el:
        return None
    return parse_money(el.get_text("", strip=True))


def normalize_date(raw: str | None) -> str | None:
    if not raw:
        return None
    s = raw.strip()
    s = re.split(r"\s*(?:Ref\.?|Order ID)\b", s, maxsplit=1)[0].strip()
    # Try common formats
    for fmt in (
        "%b %d, %Y",
        "%B %d, %Y",
        "%Y-%m-%d",
        "%m/%d/%Y",
        "%d/%m/%Y",
        "%Y/%m/%d",
    ):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    # already ISO-ish
    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        return s[:10]
    return s or None


def extract_orders_from_html(html: str) -> list[dict[str, Any]]:
    """Parse order cards from the order list page HTML."""
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.find_all("div", class_="order-item")
    if not cards:
        cards = soup.find_all("div", attrs={"data-order-id": True})

    orders: list[dict[str, Any]] = []
    seen: set[str] = set()

    for item in cards:
        order_id = None
        header_info = item.find("div", class_="order-item-header-right-info")
        header_text = header_info.get_text("\n", strip=True) if header_info else ""

        id_match = re.search(
            r"(?:Ref\.?\s*Number|Order ID)\s*[:：]?\s*(\d+)", header_text, re.I
        )
        if id_match:
            order_id = id_match.group(1)
        if not order_id and item.has_attr("data-order-id"):
            order_id = str(item["data-order-id"])
        if not order_id:
            a = item.find("a", href=re.compile(r"orderId=\d+"))
            if a:
                mm = re.search(r"orderId=(\d+)", a.get("href", ""))
                if mm:
                    order_id = mm.group(1)
        if not order_id or order_id in seen:
            continue
        seen.add(order_id)

        status_el = item.find("span", class_="order-item-header-status-text")
        status = status_el.get_text(strip=True) if status_el else None

        date_raw = None
        dm = re.search(r"(?:Date|Order date)\s*[:：]?\s*(.+)", header_text, re.I)
        if dm:
            date_raw = dm.group(1).strip()

        store_el = item.find(class_="order-item-store-name")
        store = store_el.get_text(strip=True) if store_el else None

        total_el = item.find("span", class_="order-item-content-opt-price-total")
        if not total_el:
            total_el = item.select_one("[class*='price-total']")
        order_total = money_from_el(total_el)

        items: list[dict[str, Any]] = []
        # Product rows: each .order-item-content-body has image (CSS bg) + info
        content_bodies = item.select(".order-item-content-body")
        if not content_bodies:
            # fallback: pair infos without dedicated body wrapper
            content_bodies = item.select(".order-item-content-info")

        for body in content_bodies:
            info = body if "order-item-content-info" in (body.get("class") or []) else (
                body.select_one(".order-item-content-info") or body
            )
            name_el = info.select_one(
                ".order-item-content-info-name, a[class*='name'], [class*='info-name']"
            )
            title = None
            if name_el:
                span = name_el.select_one("span[title]")
                title = (span.get("title") if span else None) or name_el.get_text(strip=True)
            if not title:
                a = info.find("a")
                title = a.get_text(strip=True) if a else None
            if not title:
                continue

            product_url = None
            product_id = None
            if name_el and name_el.name == "a":
                product_url = name_el.get("href")
            elif name_el:
                aa = name_el.find("a")
                if aa:
                    product_url = aa.get("href")
            if not product_url:
                aa = body.find("a", href=re.compile(r"/item/|\.html", re.I))
                if aa:
                    product_url = aa.get("href")
            if product_url and product_url.startswith("//"):
                product_url = "https:" + product_url
            if product_url:
                pm = re.search(r"/item/(\d+)\.html", product_url)
                if pm:
                    product_id = pm.group(1)

            number_el = info.select_one(".order-item-content-info-number")
            unit = None
            qty = None
            if number_el:
                price_wrap = number_el.select_one("[class*='es--wrap']") or number_el
                unit = money_from_el(price_wrap)
                qty_el = number_el.select_one(
                    ".order-item-content-info-number-quantity"
                )
                if qty_el:
                    qm = re.search(r"(\d+)", qty_el.get_text())
                    qty = int(qm.group(1)) if qm else None
            line_total = (
                round(unit * qty, 2) if unit is not None and qty else unit
            )

            # List page thumb (fallback). Canonical images come from order DETAIL:
            # .order-detail-item-content-img via enrich_order_images.py
            image_url = extract_product_image_url(body, prefer_detail=False)

            order_title, title_src = pick_order_page_title(
                title=title,
                title_source="order_list",
                source="order_list_html",
            )
            items.append(
                {
                    "title": order_title,
                    "order_title": order_title,
                    "title_source": title_src,
                    "qty": qty or 1,
                    "unit_price": unit,
                    "line_total": line_total,
                    "product_id": product_id,
                    "product_url": product_url,
                    "image_url": image_url,
                    "source": "order_list_html",
                }
            )

        # If no line items parsed, still keep the order shell
        orders.append(
            {
                "order_id": order_id,
                "order_date": normalize_date(date_raw),
                "status": status if status and status != "N/A" else None,
                "store": store if store and store != "N/A" else None,
                "order_total": order_total,
                "detail_url": f"https://www.aliexpress.com/p/order/detail.html?orderId={order_id}",
                "items": items,
                "source": "order_list_html",
            }
        )

    return orders


def _guess_ext(url: str, content_type: str | None = None) -> str:
    ct = (content_type or "").lower()
    if "png" in ct:
        return ".png"
    if "webp" in ct:
        return ".webp"
    if "gif" in ct:
        return ".gif"
    path = url.split("?")[0].lower()
    for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        if path.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ".jpg"


def download_item_image(
    order_id: str,
    item_index: int,
    image_url: str | None,
    *,
    product_id: str | None = None,
) -> tuple[str | None, str]:
    """
    Download order-page image to F:\\PROJECT STUFF\\ALIEXPRESS\\images\\orders\\...
    Returns (local_path or None, status).
    """
    if not image_url:
        return None, "no_url"
    ensure_media_dirs()
    order_dir = ORDER_IMAGES_DIR / str(order_id)
    order_dir.mkdir(parents=True, exist_ok=True)

    # Stable filename from URL hash so re-runs skip re-download
    digest = hashlib.sha1(image_url.encode("utf-8")).hexdigest()[:12]
    pid = (product_id or "nopid").strip() or "nopid"
    # probe existing
    for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        existing = order_dir / f"item_{item_index:02d}_{pid}_{digest}{ext}"
        if existing.exists() and existing.stat().st_size > 0:
            return str(existing), "exists"

    url = image_url
    if url.startswith("//"):
        url = "https:" + url

    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/122.0.0.0 Safari/537.36"
                ),
                "Referer": "https://www.aliexpress.com/",
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read()
            ext = _guess_ext(url, resp.headers.get("Content-Type"))
            dest = order_dir / f"item_{item_index:02d}_{pid}_{digest}{ext}"
            dest.write_bytes(data)
        from db import connect as db_connect
        from image_index import register_file

        idx = db_connect()
        try:
            _image_id, canonical, method = register_file(idx, dest, order_id)
            idx.commit()
        finally:
            idx.close()
        if method != "canonical" and canonical != str(dest):
            try:
                dest.unlink()
            except OSError:
                pass
        human_delay(0.15, 0.45)
        return canonical, "indexed" if method != "canonical" else "downloaded"
    except Exception as e:
        return None, f"error:{type(e).__name__}"


def upsert_order(conn: sqlite3.Connection, order: dict) -> tuple[int, int]:
    """Insert/replace one order + its items. Returns (orders_touched, items_written)."""
    oid = order["order_id"]
    items = order.get("items") or []
    conn.execute(
        """
        INSERT INTO orders (
            order_id, order_date, status, store, order_total, subtotal_est, discount_est,
            completeness, detail_url, tracking_url, shipping_address, payment_method,
            item_count, notes, refund_amount_total
        ) VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, ?, NULL, NULL, NULL, ?, NULL, 0)
        ON CONFLICT(order_id) DO UPDATE SET
            order_date=COALESCE(excluded.order_date, orders.order_date),
            status=COALESCE(excluded.status, orders.status),
            store=COALESCE(excluded.store, orders.store),
            order_total=COALESCE(excluded.order_total, orders.order_total),
            detail_url=COALESCE(excluded.detail_url, orders.detail_url),
            item_count=excluded.item_count,
            completeness=excluded.completeness
        """,
        (
            oid,
            order.get("order_date"),
            order.get("status"),
            order.get("store"),
            order.get("order_total"),
            "scraped",
            order.get("detail_url"),
            len(items),
        ),
    )
    # Replace line items for this order so re-scrape of the same order is clean
    conn.execute("DELETE FROM items WHERE order_id=?", (oid,))
    written = 0
    for idx, it in enumerate(items, start=1):
        title = it.get("order_title") or it.get("title")
        img = it.get("image_url")
        local_path, img_status = download_item_image(
            oid, idx, img, product_id=it.get("product_id")
        )
        gk = group_key(
            title,
            image_url=img,
            local_image_path=local_path,
            product_id=it.get("product_id"),
        )
        ik = image_key(img, local_path) or None
        cat = "Unknown / Uncategorized"
        ensure_category(conn, cat, user_created=False)
        main_purpose = "Unknown"
        conn.execute(
            """
            INSERT INTO items (
                order_id, item_index, title, order_title, display_name, group_key, image_key,
                category, category_method, main_purpose, qty, unit_price, line_total,
                product_id, product_url, image_url, local_image_path,
                local_image_by_order_path, image_download_status, source, title_source
            ) VALUES (?,?,?,?,NULL,?,?,?,'auto',?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                oid,
                idx,
                title,
                title,
                gk,
                ik,
                cat,
                main_purpose,
                it.get("qty"),
                it.get("unit_price"),
                it.get("line_total"),
                it.get("product_id"),
                it.get("product_url"),
                img,
                local_path,
                local_path,
                img_status,
                it.get("source") or "order_list_html",
                it.get("title_source") or "order_page",
            ),
        )
        written += 1
    return 1, written


def reset_db() -> None:
    ensure_data_dir()
    for p in (DB_PATH, Path(str(DB_PATH) + "-wal"), Path(str(DB_PATH) + "-shm")):
        if p.exists():
            p.unlink()
            log(f"Deleted {p}")
    conn = connect()
    ensure_schema(conn)
    conn.close()
    log(f"Empty DB ready: {DB_PATH}")


def ensure_db() -> None:
    ensure_data_dir()
    conn = connect()
    ensure_schema(conn)
    conn.close()


def _click_first(page, selectors: tuple[str, ...], *, label: str) -> bool:
    """Click the first visible match.

    AliExpress login puts `.pc-account` over the Continue button, so a normal
    click times out with "subtree intercepts pointer events". Fall back to a
    force click, then a DOM click.
    """
    for sel in selectors:
        try:
            btn = page.locator(sel).first
            if btn.count() == 0 or not btn.is_visible():
                continue
        except Exception:
            continue
        for kwargs in ({"timeout": 4000}, {"timeout": 4000, "force": True}):
            try:
                btn.click(**kwargs)
                log(f"Clicked {label} ({sel}).")
                return True
            except Exception as e:
                log(f"{label} click failed ({sel}): {type(e).__name__}")
        try:
            btn.evaluate("el => el.click()")
            log(f"Clicked {label} via DOM ({sel}).")
            return True
        except Exception as e:
            log(f"{label} DOM click failed ({sel}): {type(e).__name__}")
    return False


def _password_visible(page) -> bool:
    for sel in ("#fm-login-password", "input[name='fm-login-password']", "input[type='password']"):
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                return True
        except Exception:
            continue
    return False


def try_autofill_login(page) -> None:
    """Best-effort email/password fill; CAPTCHA / 2FA always manual."""
    email = ALIEXPRESS_EMAIL
    password = ALIEXPRESS_PASSWORD
    if not email and not password:
        log("No ALIEXPRESS_EMAIL/PASSWORD set - log in manually in the browser.")
        return
    email_filled = False
    if email:
        for sel in (
            "input.cosmos-input",
            "input[aria-label='Email or phone number']",
            "input[type='text']",
            "input[name='fm-login-id']",
            "#fm-login-id",
        ):
            try:
                loc = page.locator(sel).first
                if loc.count() and loc.is_visible():
                    loc.click(timeout=2000)
                    loc.fill("")
                    loc.type(email, delay=40)
                    email_filled = True
                    log("Filled email/phone field.")
                    human_delay(0.4, 1.2)
                    break
            except Exception as e:
                log(f"Email fill skipped ({sel}): {type(e).__name__}")
        if email_filled:
            # Enter submits the cosmos email step without fighting the overlay.
            try:
                page.keyboard.press("Enter")
                human_delay(0.8, 1.6)
            except Exception:
                pass
            if not _password_visible(page):
                _click_first(
                    page,
                    (
                        "button[aria-label='Continue']",
                        "button.cosmos-btn-primary",
                        "button[type='submit']",
                    ),
                    label="Continue",
                )
                human_delay(1.0, 2.0)
    if password:
        filled_pw = False
        deadline = time.time() + 12
        while time.time() < deadline and not filled_pw:
            for sel in ("#fm-login-password", "input[name='fm-login-password']", "input[type='password']"):
                try:
                    loc = page.locator(sel).first
                    if loc.count() and loc.is_visible():
                        loc.click(timeout=2000)
                        loc.fill("")
                        loc.type(password, delay=35)
                        filled_pw = True
                        log("Filled password field.")
                        human_delay(0.4, 1.0)
                        break
                except Exception:
                    continue
            if not filled_pw:
                time.sleep(0.4)
        if filled_pw:
            try:
                page.keyboard.press("Enter")
            except Exception:
                pass
            human_delay(0.6, 1.2)
            if _still_on_login(page):
                _click_first(
                    page,
                    (
                        "button[aria-label='Sign in']",
                        "button:has-text('Sign in')",
                        "button.cosmos-btn-primary",
                        "button[type='submit']",
                    ),
                    label="Sign in",
                )
    log("Credentials submitted if fields were found. Complete CAPTCHA/2FA if shown.")


def _still_on_login(page) -> bool:
    url = (page.url or "").lower()
    if "login" in url or "passport" in url:
        return True
    try:
        if page.locator("input[type='password'], button[aria-label='Continue']").first.is_visible():
            return True
    except Exception:
        pass
    return False


def _html_is_order_list(html: str, url: str = "") -> bool:
    if "order-item" in html or "data-order-id" in html:
        return True
    if "<title>Orders</title>" in html:
        return True
    return "order/index" in (url or "").lower() and "order-item-header" in html


def wait_until_left_login(page, timeout_sec: int) -> bool:
    """Wait until the login form is gone. Do not navigate away during this."""
    log(f"Waiting up to {timeout_sec}s for login to finish...")
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if not _still_on_login(page):
            log(f"Left login page: {page.url}")
            return True
        time.sleep(1)
    log(f"Still on login after {timeout_sec}s: {page.url}")
    return False


def open_order_list(page) -> None:
    page.goto(ORDER_LIST_URL, wait_until="domcontentloaded", timeout=90000)
    human_delay(2.0, 4.0)


def wait_until_logged_in(page, timeout_sec: int = 600) -> None:
    log(f"Waiting up to {timeout_sec}s for you to finish login...")
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        url = page.url or ""
        if "login" not in url.lower() and "passport" not in url.lower():
            # try open orders
            try:
                page.goto(ORDER_LIST_URL, wait_until="domcontentloaded", timeout=60000)
                human_delay(2, 4)
                if "login" not in (page.url or "").lower():
                    html = page.content()
                    if "order-item" in html or "Ref." in html or "Order ID" in html:
                        log("Looks logged in (order list visible).")
                        return
            except Exception:
                pass
        time.sleep(2)
    raise SystemExit("Login wait timed out. Re-run after signing in.")


def click_next_page(page) -> bool:
    """Click next / load-more on order list. Returns False if no next."""
    selectors = [
        "button.comet-btn.comet-btn-large.comet-btn-borderless",
        "button:has-text('Next')",
        "button:has-text('Show more')",
        "button:has-text('Load more')",
        ".comet-pagination-next:not(.comet-pagination-disabled)",
        "li.comet-pagination-next:not(.comet-pagination-disabled) button",
        "button[aria-label='Next']",
    ]
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() == 0:
                continue
            if not loc.is_visible():
                continue
            disabled = loc.get_attribute("disabled")
            cls = loc.get_attribute("class") or ""
            if disabled is not None or "disabled" in cls:
                continue
            loc.scroll_into_view_if_needed()
            human_delay(0.3, 0.8)
            loc.click(timeout=5000)
            return True
        except Exception:
            continue
    return False


def _parse_order_date(value: str | None) -> datetime | None:
    """Parse YYYY-MM-DD (or longer) order_date for cutoff checks."""
    if not value:
        return None
    s = str(value).strip()[:10]
    try:
        return datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        return None


# Terminal / closed states — past-month scrape skips these when older than cutoff.
# Everything else (Awaiting delivery, Processing, Paid, etc.) is always refreshed.
_TERMINAL_STATUS_EXACT = frozenset(
    {
        "completed",
        "expired",
        "canceled",
        "cancelled",
        "closed",
        "finished",
        "order completed",
        "order expired",
        "order canceled",
        "order cancelled",
    }
)


def is_terminal_status(status: str | None) -> bool:
    """True if order is finished (Completed / Expired / Canceled-ish)."""
    if not status:
        return False  # unknown → treat as open, keep refreshing
    s = re.sub(r"\s+", " ", str(status).strip().lower())
    if s in _TERMINAL_STATUS_EXACT:
        return True
    if s.startswith("cancel"):
        return True
    if "completed" in s and "not completed" not in s:
        return True
    if "expired" in s:
        return True
    return False


def run_scrape(
    *,
    max_pages: int | None,
    login_wait: bool,
    headless: bool,
    mode: str = "recent",
    days: int = 30,
) -> None:
    """
    mode:
      recent — DEFAULT: upsert past `days` days PLUS any still-open orders
               (not Completed / Expired / Canceled), even if older;
               stop paging once a page has only older terminal orders.
      all    — full list refresh (every page until Next ends).
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise SystemExit(
            "Playwright not installed. Run:\n"
            "  py -3.12 -m pip install playwright\n"
            "  py -3.12 -m playwright install chromium"
        ) from e

    mode = (mode or "recent").strip().lower()
    if mode not in ("recent", "all"):
        mode = "recent"
    days = max(1, int(days or 30))
    cutoff = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    # inclusive window: today going back (days-1) calendar days ≈ past month when days=30
    from datetime import timedelta

    cutoff = cutoff - timedelta(days=days - 1)

    ensure_data_dir()
    ensure_media_dirs()
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    ensure_db()
    log(f"Pictures -> {ORDER_IMAGES_DIR}")
    log(f"DB       -> {DB_PATH}  (append/resume; use --reset-db only once)")
    if mode == "recent":
        log(f"Mode     -> recent (past {days} day(s), cutoff {cutoff.date().isoformat()})")
        log("           + always refresh open orders (not Completed/Expired/Canceled)")
        log("           stops when a full page is only older terminal orders")
    else:
        log("Mode     -> all (entire order list refresh)")

    conn = connect()
    ensure_schema(conn)

    all_orders: dict[str, dict] = {}
    skipped_old = 0
    kept_open_old = 0
    pages_done = 0

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=headless,
            viewport={"width": 1400, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = context.pages[0] if context.pages else context.new_page()

        log("Opening order list...")
        open_order_list(page)
        if not _html_is_order_list(page.content(), page.url or ""):
            log(f"Not logged in ({page.url}). Starting login.")
            if "login" not in (page.url or "").lower() and "passport" not in (page.url or "").lower():
                page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=90000)
                human_delay(1.5, 3.0)
            try_autofill_login(page)
            # --no-login-wait means do not block for a human. It must still wait
            # for the sign-in redirect; navigating immediately cancels login and
            # the order URL bounces to the homepage.
            settled = wait_until_left_login(page, 45 if not login_wait else 20)
            if login_wait and _still_on_login(page):
                wait_until_logged_in(page, timeout_sec=600)
            elif not settled:
                raise SystemExit(
                    "Login did not finish (CAPTCHA, 2FA, or rejected sign-in). "
                    "Re-run without --no-login-wait and complete it in the browser."
                )
            open_order_list(page)

        human_delay(1.5, 3.0)

        while True:
            pages_done += 1
            log(f"--- Page {pages_done} ---")
            # scroll to load lazy content
            for _ in range(3):
                page.mouse.wheel(0, 1400)
                human_delay(0.6, 1.4)

            html = page.content()
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            raw_path = RAW_DIR / f"orders_page_{pages_done:04d}_{stamp}.html"
            raw_path.write_text(html, encoding="utf-8")
            log(f"Saved raw HTML: {raw_path.name}")

            if pages_done == 1 and not _html_is_order_list(html, page.url or ""):
                raise SystemExit(
                    "Not on the AliExpress order list (still on login or the homepage). "
                    f"Saved {raw_path.name}. Re-run without --no-login-wait and finish "
                    "CAPTCHA/2FA in the browser window."
                )

            batch = extract_orders_from_html(html)
            log(f"Parsed {len(batch)} order cards on this page")

            new_on_page = 0
            items_written = 0
            kept_on_page = 0
            old_on_page = 0
            dated_on_page = 0
            open_old_on_page = 0
            terminal_old_on_page = 0

            for o in batch:
                oid = o["order_id"]
                od = _parse_order_date(o.get("order_date"))
                st = o.get("status")
                if mode == "recent":
                    if od is not None:
                        dated_on_page += 1
                        if od < cutoff:
                            old_on_page += 1
                            # Still refresh open/in-progress orders (not done)
                            if is_terminal_status(st):
                                terminal_old_on_page += 1
                                skipped_old += 1
                                continue
                            open_old_on_page += 1
                            kept_open_old += 1
                    # undated: still keep (safer than dropping)
                if oid not in all_orders:
                    new_on_page += 1
                all_orders[oid] = o
                kept_on_page += 1
                _, iw = upsert_order(conn, o)
                items_written += iw
            conn.commit()
            log(
                f"Upserted page -> kept {kept_on_page}/{len(batch)} "
                f"(run total {len(all_orders)}, +{new_on_page} first-seen this run), "
                f"items written {items_written}"
            )
            if mode == "recent" and (terminal_old_on_page or open_old_on_page):
                log(
                    f"  older than cutoff: kept open {open_old_on_page}, "
                    f"skipped terminal {terminal_old_on_page}"
                )

            if max_pages is not None and pages_done >= max_pages:
                log(f"Reached --max-pages {max_pages}")
                break

            # Recent mode: list is newest-first. Stop only when we kept nothing
            # (page is only older terminal/completed orders).
            if mode == "recent" and batch:
                if kept_on_page == 0 and dated_on_page > 0 and old_on_page >= dated_on_page:
                    log(
                        f"Stop: page has only older terminal orders "
                        f"(before {cutoff.date().isoformat()})"
                    )
                    break
                if (
                    kept_on_page == 0
                    and dated_on_page > 0
                    and old_on_page == len(batch)
                    and terminal_old_on_page == len(batch)
                ):
                    log(
                        f"Stop: entire page older than "
                        f"{cutoff.date().isoformat()} and terminal"
                    )
                    break

            page_delay()
            if not click_next_page(page):
                log("No next page control found - done.")
                break
            # wait for content change
            human_delay(2.0, 5.0)
            try:
                page.wait_for_load_state("networkidle", timeout=30000)
            except Exception:
                human_delay(2.0, 4.0)

        context.close()

    # summary dump
    summary = {
        "scraped_at": datetime.now().isoformat(),
        "mode": mode,
        "days": days if mode == "recent" else None,
        "cutoff": cutoff.date().isoformat() if mode == "recent" else None,
        "pages": pages_done,
        "orders_upserted_this_run": len(all_orders),
        "skipped_old_terminal": skipped_old,
        "kept_open_older_than_cutoff": kept_open_old,
        "db": str(DB_PATH),
    }
    (RAW_DIR / "last_scrape_summary.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8"
    )

    n_orders = conn.execute("SELECT COUNT(*) c FROM orders").fetchone()["c"]
    n_items = conn.execute("SELECT COUNT(*) c FROM items").fetchone()["c"]
    n_groups = conn.execute(
        "SELECT COUNT(DISTINCT group_key) c FROM items"
    ).fetchone()["c"]
    conn.close()

    log("")
    log("=== Scrape complete ===")
    log(f"Mode:     {mode}" + (f" (past {days} days)" if mode == "recent" else " (entire list)"))
    log(
        f"This run: {len(all_orders)} orders upserted, "
        f"{skipped_old} skipped (old+terminal), "
        f"{kept_open_old} open older-than-cutoff refreshed"
    )
    log(f"DB:       {DB_PATH}")
    log(f"Orders:   {n_orders}")
    log(f"Items:    {n_items}")
    log(f"Groups:   {n_groups} (name + image)")
    log(f"Pictures: {ORDER_IMAGES_DIR}")
    log(f"Raw HTML: {RAW_DIR}")
    log("Start UI:  py -3.12 app.py")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Slow AliExpress order scraper (default: past month only)"
    )
    ap.add_argument(
        "--reset-db",
        action="store_true",
        help="ONE-TIME: wipe aliexpress.sqlite before scrape (default is keep/append)",
    )
    scope = ap.add_mutually_exclusive_group()
    scope.add_argument(
        "--recent",
        action="store_true",
        help="Past N days + open (non-terminal) orders (DEFAULT).",
    )
    scope.add_argument(
        "--all",
        action="store_true",
        help="Entire order list refresh (every page until Next ends)",
    )
    ap.add_argument(
        "--days",
        type=int,
        default=30,
        help="With --recent (default mode): day window ending today (default 30)",
    )
    ap.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="Stop after N list pages (for testing)",
    )
    ap.add_argument(
        "--no-login-wait",
        action="store_true",
        help="Do not wait for manual login (use saved profile cookies)",
    )
    ap.add_argument(
        "--headless",
        action="store_true",
        help="Headless Chrome (not recommended for first login)",
    )
    args = ap.parse_args(argv)

    if args.reset_db:
        reset_db()
    else:
        ensure_db()

    mode = "all" if args.all else "recent"

    run_scrape(
        max_pages=args.max_pages,
        login_wait=not args.no_login_wait,
        headless=args.headless,
        mode=mode,
        days=args.days,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
