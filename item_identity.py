"""
Item naming + identity rules.

- Item name comes from the **order page** (order list / order detail), not product-page OG tags.
- Two lines with the same name but **different order images** are **separate items**
  (group_key includes the image fingerprint).
"""
from __future__ import annotations

import hashlib
import re
from urllib.parse import urlparse

# Prefer these source labels when choosing the order-page title
ORDER_PAGE_SOURCES = {
    "order_list_html",
    "order_list_html_collapsed",
    "order_detail",
    "order_detail_html",
    "order_page",
    "order_list",
}

PRODUCT_PAGE_TITLE_MARKERS = (
    "product_page",
    "product_page:og",
    "og:title",
    "product_og",
)


def normalize_title(title: str | None) -> str:
    t = (title or "").strip()
    t = re.sub(r"\s+", " ", t)
    return t


def is_product_page_title_source(title_source: str | None) -> bool:
    s = (title_source or "").strip().lower()
    return any(m in s for m in PRODUCT_PAGE_TITLE_MARKERS)


def is_order_page_source(source: str | None) -> bool:
    s = (source or "").strip().lower()
    if not s:
        return False
    if s in ORDER_PAGE_SOURCES:
        return True
    return s.startswith("order_") or "order_list" in s or "order_detail" in s


def pick_order_page_title(
    *,
    title: str | None,
    title_source: str | None = None,
    source: str | None = None,
    fallback_title: str | None = None,
) -> tuple[str | None, str]:
    """
    Return (title, title_source_label).

    Prefer non-product-page titles. If the only title is from product page OG,
    keep fallback_title when available (e.g. from orders_with_items.json).
    """
    primary = normalize_title(title) or None
    fallback = normalize_title(fallback_title) or None

    if primary and not is_product_page_title_source(title_source):
        src = "order_page"
        if is_order_page_source(source):
            src = "order_page"
        elif title_source:
            src = f"order_page:{title_source}"
        return primary, src

    if fallback:
        return fallback, "order_page:fallback"

    if primary:
        # Last resort — still store it but mark product page origin
        return primary, (title_source or "product_page")

    return None, "missing"


def normalize_image_url(url: str | None) -> str:
    """Stable fingerprint for the order-page product image."""
    if not url:
        return ""
    u = url.strip()
    if not u:
        return ""
    # drop query/fragment
    u = u.split("#")[0].split("?")[0]
    # normalize common AliCDN size suffixes: _220x220.jpg, .jpg_200x200.jpg etc.
    u = re.sub(r"_\d+x\d+(q\d+)?\.(jpg|jpeg|png|webp)$", r".\2", u, flags=re.I)
    u = re.sub(r"\.(jpg|jpeg|png|webp)_\d+x\d+[^/]*$", r".\1", u, flags=re.I)
    # lower + collapse host path noise slightly
    try:
        parsed = urlparse(u)
        path = parsed.path or u
        host = (parsed.netloc or "").lower()
        return f"{host}{path}".lower().rstrip("/")
    except Exception:
        return u.lower().rstrip("/")


def image_key(url: str | None, local_path: str | None = None) -> str:
    norm = normalize_image_url(url)
    if norm:
        return norm
    if local_path:
        # use filename only so path prefix differences don't split identities
        name = local_path.replace("\\", "/").split("/")[-1].lower()
        return f"local:{name}"
    return ""


def group_key(
    order_title: str | None,
    image_url: str | None = None,
    local_image_path: str | None = None,
    product_id: str | None = None,
    image_id: int | None = None,
) -> str:
    """
    Identity for "By Item" grouping.

    Same main image is one item, even when the title differs.
    No image: fall back to order-page title.
    """
    if image_id:
        return f"img:{int(image_id)}"
    img = image_key(image_url, local_image_path)
    title = normalize_title(order_title).lower()
    if img:
        digest = hashlib.sha1(f"imgkey||{img}".encode("utf-8")).hexdigest()[:16]
        return f"img~{digest}"
    pid = (product_id or "").strip()
    raw = f"{title}||pid:{pid}" if title or pid else "untitled||"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    prefix = (title[:48] if title else "untitled").replace("|", " ").replace("~", "-")
    return f"{prefix}~{digest}"


def effective_name(display_name: str | None, order_title: str | None, title: str | None) -> str:
    for v in (display_name, order_title, title):
        n = normalize_title(v)
        if n:
            return n
    return "(untitled)"
