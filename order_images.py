"""
Product image extraction for AliExpress order pages.

Canonical image element (order DETAIL page, per line item):
  .order-detail-item-content-img

Also supports order LIST page fallback:
  .order-item-content-img
"""
from __future__ import annotations

import re
from typing import Any

from bs4 import BeautifulSoup

# Preferred → fallback selectors for the product thumb on order pages
DETAIL_IMG_SELECTORS = (
    ".order-detail-item-content-img",
    "[class*='order-detail-item-content-img']",
)
LIST_IMG_SELECTORS = (
    ".order-item-content-img",
    "[class*='order-item-content-img']",
)

_BANNER_MARKERS = (
    "/272x80",
    "avatar",
    "flag",
    "icon",
    "logo",
    "sprite",
)


def is_product_image_url(url: str | None) -> bool:
    if not url or url.startswith("data:"):
        return False
    u = url.lower().split("?")[0]
    if any(m in u for m in _BANNER_MARKERS):
        return False
    if "alicdn" in u or "aliexpress-media" in u or "ae01" in u or "ae-" in u:
        m = re.search(r"/(\d+)x(\d+)\.(?:png|jpg|jpeg|webp)$", u)
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            if w > 0 and h > 0 and (w / max(h, 1) > 2.5 or h / max(w, 1) > 2.5):
                return False
        return True
    return False


def normalize_url(url: str | None) -> str | None:
    if not url:
        return None
    u = url.strip()
    if u.startswith("//"):
        u = "https:" + u
    return u


def extract_bg_image_url(style: str | None) -> str | None:
    if not style:
        return None
    m = re.search(
        r"background(?:-image)?\s*:\s*url\(\s*['\"]?(https?://[^)'\"]+|//[^)'\"]+)['\"]?\s*\)",
        style,
        re.I,
    )
    if not m:
        return None
    return normalize_url(m.group(1))


def image_url_from_el(el) -> str | None:
    """Read product image from a .*-content-img element (bg or <img>)."""
    if el is None:
        return None
    url = extract_bg_image_url(el.get("style"))
    if is_product_image_url(url):
        return url
    # sometimes style on child
    for child in el.find_all(style=True, limit=5):
        url = extract_bg_image_url(child.get("style"))
        if is_product_image_url(url):
            return url
    img = el.find("img")
    if img:
        src = normalize_url(
            img.get("src") or img.get("data-src") or img.get("data-lazy-src")
        )
        if is_product_image_url(src):
            return src
    return None


def extract_product_image_url(container, *, prefer_detail: bool = True) -> str | None:
    """
    Prefer .order-detail-item-content-img (order detail page),
    then .order-item-content-img (order list).
    """
    selectors = (
        DETAIL_IMG_SELECTORS + LIST_IMG_SELECTORS
        if prefer_detail
        else LIST_IMG_SELECTORS + DETAIL_IMG_SELECTORS
    )
    for sel in selectors:
        for el in container.select(sel):
            url = image_url_from_el(el)
            if url:
                return url
    # last resort: any product-like bg/img in container
    for el in container.find_all(style=True):
        url = extract_bg_image_url(el.get("style"))
        if is_product_image_url(url):
            return url
    for img in container.select("img"):
        src = normalize_url(
            img.get("src") or img.get("data-src") or img.get("data-lazy-src")
        )
        if is_product_image_url(src):
            return src
    return None


def _text(el) -> str | None:
    if not el:
        return None
    span = el.select_one("span[title]")
    if span and span.get("title"):
        return span.get("title").strip()
    t = el.get_text(" ", strip=True)
    return t or None


def extract_items_from_order_detail_html(html: str) -> list[dict[str, Any]]:
    """
    Parse line items from an order DETAIL page.

    Primary image selector: .order-detail-item-content-img
    """
    soup = BeautifulSoup(html, "html.parser")
    items: list[dict[str, Any]] = []

    # Common wrappers around each line item on detail page
    blocks = soup.select(
        ".order-detail-item, "
        "[class*='order-detail-item'], "
        ".order-detail-item-content, "
        "[class*='order-detail-item-content']"
    )
    # Prefer blocks that actually contain the detail image
    detail_imgs = soup.select(", ".join(DETAIL_IMG_SELECTORS))
    if detail_imgs:
        seen = set()
        for img_el in detail_imgs:
            # climb to a reasonable item container
            block = img_el
            for _ in range(8):
                if block is None:
                    break
                cls = " ".join(block.get("class") or [])
                if "order-detail-item" in cls and "content-img" not in cls:
                    break
                parent = block.parent
                if parent is None or parent == block:
                    break
                block = parent
            if block is None:
                block = img_el.parent or img_el

            image_url = image_url_from_el(img_el)
            if not image_url:
                continue

            title = None
            for sel in (
                ".order-detail-item-content-info-name",
                "[class*='item-content-info-name']",
                "[class*='product-name']",
                "a[href*='/item/']",
            ):
                title = _text(block.select_one(sel))
                if title:
                    break
            if not title:
                a = block.find("a", href=re.compile(r"/item/"))
                title = _text(a) if a else None

            product_url = None
            product_id = None
            a = block.find("a", href=re.compile(r"/item/|\.html"))
            if a and a.get("href"):
                product_url = normalize_url(a.get("href"))
                m = re.search(r"/item/(\d+)\.html", product_url or "")
                if m:
                    product_id = m.group(1)

            key = (image_url, product_id, (title or "")[:80])
            if key in seen:
                continue
            seen.add(key)

            qty = None
            unit = None
            qty_el = block.select_one(
                "[class*='quantity'], [class*='info-number-quantity']"
            )
            if qty_el:
                qm = re.search(r"(\d+)", qty_el.get_text())
                qty = int(qm.group(1)) if qm else None

            items.append(
                {
                    "title": title,
                    "order_title": title,
                    "product_id": product_id,
                    "product_url": product_url,
                    "image_url": image_url,
                    "qty": qty,
                    "unit_price": unit,
                    "source": "order_detail_html",
                    "title_source": "order_page",
                    "image_source": "order-detail-item-content-img",
                }
            )
        if items:
            return items

    # Fallback: walk blocks without explicit detail-img hits
    for block in blocks:
        image_url = extract_product_image_url(block, prefer_detail=True)
        if not image_url:
            continue
        title = _text(
            block.select_one(
                ".order-detail-item-content-info-name, [class*='info-name'], a[href*='/item/']"
            )
        )
        product_url = None
        product_id = None
        a = block.find("a", href=re.compile(r"/item/"))
        if a:
            product_url = normalize_url(a.get("href"))
            m = re.search(r"/item/(\d+)\.html", product_url or "")
            if m:
                product_id = m.group(1)
        items.append(
            {
                "title": title,
                "order_title": title,
                "product_id": product_id,
                "product_url": product_url,
                "image_url": image_url,
                "source": "order_detail_html",
                "title_source": "order_page",
                "image_source": "order-detail-item-content-img",
            }
        )
    return items
