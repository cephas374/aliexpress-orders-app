"""
Slow AliExpress refunds/returns scraper → app SQLite.

Uses Playwright + persistent profile (same family as scrape_orders).
Credentials from .env via config.py.

Usage:
  py -3.12 scrape_refunds.py                 # DEFAULT: past month only
  py -3.12 scrape_refunds.py --all           # entire refunds list refresh
  py -3.12 scrape_refunds.py --days 14       # custom recent window
  py -3.12 scrape_refunds.py --auto-login
  scrape_refunds.bat

Does NOT wipe orders — only upserts refunds and updates order refund totals.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from browser_session import (
    ensure_on_page,
    launch_context,
    log as blog,
    resolve_profile_dir,
)
from config import DB_PATH, DATA_DIR, ensure_data_dir
from db import connect, ensure_schema
from scrape_helpers import human_delay, page_delay

REFUND_URL = "https://www.aliexpress.com/p/refund-dispute/list.html?spm=a2g0o.order_list"
LIST_API = "mtop.aliexpress.buyer.reverse.queryReverseOrderPageListForBuyer"
STATUS_API = "mtop.aliexpress.buyer.reverse.queryReverseOrderStatusScreenItems"

OUT_DIR = DATA_DIR / "scrape_raw" / "refunds"

PAGE_SIZE = 10
MAX_PAGES_PER_STATUS = 80
MAX_UI_PAGES = 50
LOGIN_WAIT_SEC = 900

# Body / HTML markers that mean the refunds UI (or empty list) is really loaded
REFUND_MARKERS = [
    "refund",
    "return",
    "dispute",
    "reverse",
    "no records",
    "no data",
    "search",
    "awaiting",
]
REFUND_HTML_MARKERS = [
    "refund-dispute",
    "queryReverseOrder",
    "reverseOrder",
    "comet-btn",
]

STATUS_MAP = {
    1: "All",
    2: "In progress",
    3: "Awaiting returns",
    4: "Complete",
    5: "Cancelled",
}


def log(msg: str) -> None:
    from scrape_helpers import safe_print

    safe_print(msg)


def save_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")


def dig(obj: Any, *keys, default=None):
    cur = obj
    for k in keys:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k)
    return default if cur is None else cur


def g(rec: dict, *keys, default=None):
    for k in keys:
        if rec.get(k) not in (None, ""):
            return rec[k]
        for nest in (
            "reverseOrder",
            "reverseOrderDTO",
            "order",
            "tradeOrder",
            "baseInfo",
            "refundInfo",
        ):
            sub = rec.get(nest)
            if isinstance(sub, dict) and sub.get(k) not in (None, ""):
                return sub[k]
    return default


def money_from_price_obj(obj):
    if obj is None:
        return None, "USD"
    if isinstance(obj, (int, float)):
        return float(obj), "USD"
    if isinstance(obj, str):
        m = re.search(r"([0-9]+(?:\.[0-9]+)?)", obj.replace(",", ""))
        return (float(m.group(1)) if m else None), "USD"
    if isinstance(obj, dict):
        currency = obj.get("currency") or obj.get("currencyCode") or "USD"
        if obj.get("formatMoney"):
            m = re.search(
                r"([0-9]+(?:\.[0-9]+)?)", str(obj["formatMoney"]).replace(",", "")
            )
            if m:
                return float(m.group(1)), currency
        if obj.get("cent") is not None:
            try:
                return float(obj["cent"]) / 100.0, currency
            except Exception:
                pass
        if obj.get("amount") is not None:
            try:
                return float(obj["amount"]), currency
            except Exception:
                pass
    return None, "USD"


def extract_records_from_payload(payload: Any) -> list[dict]:
    if not payload:
        return []
    candidates = [payload]
    if isinstance(payload, dict):
        if "res" in payload:
            candidates.append(payload["res"])
        if "data" in payload:
            candidates.append(payload.get("data"))
        res = payload.get("res")
        if isinstance(res, dict) and "data" in res:
            candidates.append(res.get("data"))

    out: list[dict] = []
    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        module = cand.get("module") if isinstance(cand.get("module"), (dict, list)) else cand
        items = None
        if isinstance(module, dict):
            items = module.get("items")
        elif isinstance(module, list):
            items = module
        if not isinstance(items, list) or not items:
            continue

        if isinstance(items[0], dict) and (
            "reverseOrderLines" in items[0] or "shopName" in items[0]
        ):
            for it in items:
                if not isinstance(it, dict):
                    continue
                shop = it.get("shopName") or ""
                lines = it.get("reverseOrderLines")
                if isinstance(lines, list) and lines:
                    for line in lines:
                        if isinstance(line, dict):
                            rec = dict(line)
                            rec["_shopName"] = shop
                            out.append(rec)
                elif it.get("tradeOrderId") or it.get("reverseOrderId"):
                    rec = dict(it)
                    rec["_shopName"] = shop
                    out.append(rec)
            if out:
                return out

        if isinstance(items[0], dict) and (
            "tradeOrderId" in items[0]
            or "reverseOrderId" in items[0]
            or "aeItemDTO" in items[0]
        ):
            return [x for x in items if isinstance(x, dict)]
    return out


def flatten_record(rec: dict) -> dict:
    item = rec.get("aeItemDTO") or {}
    seller = rec.get("seller") or {}
    amount, currency = money_from_price_obj(item.get("itemUnitPrice"))
    if amount is None:
        amount = g(
            rec,
            "refundAmount",
            "applyRefundAmount",
            "refundMoney",
            "amount",
            "money",
            "canRefundAmount",
        )
        if isinstance(amount, dict):
            amount, currency = money_from_price_obj(amount)

    status_code = rec.get("reverseStatus")
    status = STATUS_MAP.get(status_code, str(status_code) if status_code is not None else "")
    if not status:
        status = str(
            g(
                rec,
                "reverseStatusName",
                "displayStatus",
                "statusName",
                "statusDesc",
                "status",
                default="",
            )
            or ""
        )

    skus = item.get("skuDTOList") or []
    sku_text = ", ".join(
        str(s.get("skuValue") or s.get("skuId") or "").strip()
        for s in skus
        if isinstance(s, dict)
    )
    title = item.get("itemTitle") or g(rec, "itemTitle", "productName", "title", default="")
    products = [
        {
            "title": title,
            "qty": item.get("itemCount"),
            "product_id": item.get("itemId"),
            "image": item.get("itemPicUrl"),
            "price": amount,
            "sku": sku_text,
            "product_url": item.get("itemDetailUrl"),
        }
    ]
    shop = (
        rec.get("_shopName")
        or (seller.get("storeName") if isinstance(seller, dict) else None)
        or g(rec, "shopName", "storeName", "sellerName", "supplierName", default="")
        or ""
    )
    return {
        "refund_id": str(
            rec.get("reverseOrderLineId")
            or rec.get("reverseOrderId")
            or g(rec, "refundId", "disputeId", "id", default="")
            or ""
        ),
        "order_id": str(
            rec.get("tradeOrderId") or g(rec, "orderId", "parentOrderId", default="") or ""
        ),
        "status": status,
        "refund_amount": amount,
        "currency": currency,
        "reason": str(
            rec.get("timeoutTypeText")
            or rec.get("timeoutTriggerText")
            or g(rec, "reason", "reasonText", "applyReason", "refundReason", default="")
            or ""
        ),
        "shop": str(shop),
        "created_at": str(
            rec.get("gmtCreateFormat")
            or rec.get("gmtCreate")
            or g(rec, "createTime", "createdAt", "applyTime", default="")
            or ""
        ),
        "product_titles": title or "",
        "product_count": 1 if title else 0,
        "products_json": json.dumps(products, ensure_ascii=False),
        "raw_json": json.dumps(rec, ensure_ascii=False),
    }


def dedupe(rows: list[dict]) -> list[dict]:
    out, seen = [], set()
    for r in rows:
        key = (
            r.get("refund_id"),
            r.get("order_id"),
            r.get("status"),
            r.get("created_at"),
            r.get("refund_amount"),
            r.get("product_titles"),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def parse_refund_date(value: str | None) -> datetime | None:
    """Parse refund created_at (e.g. '2023-12-06 15:40:43', epoch ms, or ISO)."""
    if value is None or value == "":
        return None
    s = str(value).strip()
    if not s:
        return None
    # epoch seconds / milliseconds
    if re.fullmatch(r"\d{10,13}", s):
        try:
            ts = int(s)
            if ts > 10_000_000_000:
                ts //= 1000
            return datetime.fromtimestamp(ts)
        except (ValueError, OSError, OverflowError):
            return None
    # YYYY-MM-DD...
    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        try:
            return datetime.strptime(s[:10], "%Y-%m-%d")
        except ValueError:
            return None
    for fmt in (
        "%b %d, %Y",
        "%B %d, %Y",
        "%m/%d/%Y",
        "%d/%m/%Y",
        "%Y/%m/%d",
    ):
        try:
            return datetime.strptime(s[:32], fmt)
        except ValueError:
            continue
    return None


def page_date_stats(
    flat_rows: list[dict], cutoff: datetime
) -> tuple[int, int, int]:
    """Return (dated, old, kept) counts vs cutoff (inclusive day window)."""
    dated = old = kept = 0
    for r in flat_rows:
        dt = parse_refund_date(r.get("created_at"))
        if dt is None:
            kept += 1  # undated: keep
            continue
        dated += 1
        if dt < cutoff:
            old += 1
        else:
            kept += 1
    return dated, old, kept


def filter_rows_by_cutoff(rows: list[dict], cutoff: datetime) -> tuple[list[dict], int]:
    """Keep rows on/after cutoff; undated kept. Returns (kept, skipped_old)."""
    kept: list[dict] = []
    skipped = 0
    for r in rows:
        dt = parse_refund_date(r.get("created_at"))
        if dt is not None and dt < cutoff:
            skipped += 1
            continue
        kept.append(r)
    return kept, skipped


class RefundCollector:
    def __init__(self, *, mode: str = "recent", cutoff: datetime | None = None):
        self.records: list[dict] = []
        self.mode = (mode or "recent").strip().lower()
        self.cutoff = cutoff
        self.skipped_old = 0

    def _accept_flat(self, flat: dict) -> bool:
        if self.mode != "recent" or self.cutoff is None:
            return True
        dt = parse_refund_date(flat.get("created_at"))
        if dt is not None and dt < self.cutoff:
            self.skipped_old += 1
            return False
        return True

    def add_payload(self, payload: Any, source: str = "") -> int:
        recs = extract_records_from_payload(payload)
        before = len(self.records)
        for rec in recs:
            flat = flatten_record(rec)
            if self._accept_flat(flat):
                self.records.append(flat)
        added = len(self.records) - before
        if added:
            log(f"  +{added} from {source or 'payload'}")
        return added

    def unique_rows(self) -> list[dict]:
        return dedupe(self.records)


def mtop_available(page) -> bool:
    try:
        return bool(
            page.evaluate(
                "() => !!(window.lib && window.lib.mtop && window.lib.mtop.request)"
            )
        )
    except Exception:
        return False


def call_mtop(page, api: str, data: dict, timeout_ms: int = 25000) -> dict:
    data = dict(data or {})
    data.setdefault("lang", "en_US")
    try:
        return page.evaluate(
            """async ({api, data, timeoutMs}) => {
              return await new Promise((resolve) => {
                const timer = setTimeout(
                  () => resolve({ok:false, err:'timeout'}),
                  timeoutMs
                );
                try {
                  if (!(window.lib && window.lib.mtop && window.lib.mtop.request)) {
                    clearTimeout(timer);
                    resolve({ok:false, err:'lib.mtop not ready'});
                    return;
                  }
                  const payload = Object.assign({lang: 'en_US'}, data || {});
                  window.lib.mtop.request(
                    {api, v:'1.0', data: payload, type:'GET', dataType:'json', timeout: timeoutMs},
                    (res) => { clearTimeout(timer); resolve({ok:true, res}); },
                    (err) => { clearTimeout(timer); resolve({ok:false, err: err && (err.ret || err.message || String(err))}); }
                  );
                } catch (e) {
                  clearTimeout(timer);
                  resolve({ok:false, err:String(e)});
                }
              });
            }""",
            {"api": api, "data": data, "timeoutMs": timeout_ms},
        )
    except Exception as e:
        return {"ok": False, "err": str(e)}


def select_all_and_search(page, collector: RefundCollector) -> None:
    log('Select status "All" + Search...')
    human_delay(1.0, 2.0)

    def _on_resp(response):
        try:
            url = response.url or ""
            if LIST_API not in url and "queryReverseOrderPageListForBuyer" not in url:
                return
            if response.status != 200:
                return
            try:
                data = response.json()
            except Exception:
                return
            collector.add_payload(data, source="network:search")
        except Exception:
            pass

    page.on("response", _on_resp)

    try:
        tab = page.locator("text=/^\\s*All\\s*$/i").first
        if tab.count() and tab.is_visible():
            tab.click(timeout=2000)
            human_delay(0.5, 1.0)
    except Exception:
        pass

    for sel in (
        "button:has-text('Search')",
        "[class*='searchMain'] button",
        "button.comet-btn-primary",
    ):
        try:
            btn = page.locator(sel).first
            if btn.count() and btn.is_visible():
                btn.click(timeout=3000)
                log(f"Clicked Search ({sel})")
                break
        except Exception:
            continue

    human_delay(2.0, 4.0)


def _should_stop_recent_page(
    flat_rows: list[dict], cutoff: datetime | None, mode: str
) -> bool:
    """List is newest-first (sortOrder DESC). Stop when page is entirely older."""
    if mode != "recent" or cutoff is None or not flat_rows:
        return False
    dated, old, kept = page_date_stats(flat_rows, cutoff)
    if dated > 0 and old >= dated and kept == 0:
        return True
    if dated > 0 and old == len(flat_rows):
        return True
    return False


def collect_via_api(page, collector: RefundCollector) -> None:
    if not mtop_available(page):
        # wait a bit for SPA
        for _ in range(30):
            if mtop_available(page):
                break
            page.mouse.wheel(0, 300)
            time.sleep(1)
    if not mtop_available(page):
        log("lib.mtop not available - skip API paging")
        return

    # Recent: "All" tab is enough (status=1). Full: walk every status bucket.
    status_codes = [1] if collector.mode == "recent" else [1, 2, 3, 4, 5]
    for status in status_codes:
        for page_no in range(1, MAX_PAGES_PER_STATUS + 1):
            data = {
                "pageNo": page_no,
                "shopName": "",
                "reverseStatus": status,
                "tradeOrderId": "",
                "size": PAGE_SIZE,
                "sortOrder": "DESC",
                "shipTo": "US",
            }
            resp = call_mtop(page, LIST_API, data)
            save_json(OUT_DIR / f"api_status_{status}_page_{page_no}.json", resp)
            items = extract_records_from_payload(resp)
            flat = [flatten_record(x) for x in items]
            log(f"  status={status} page={page_no} n={len(items)}")
            if not items:
                break
            collector.add_payload(resp, source=f"api:{status}:{page_no}")
            if _should_stop_recent_page(flat, collector.cutoff, collector.mode):
                log(
                    f"  stop status={status}: page older than cutoff "
                    f"{collector.cutoff.date().isoformat() if collector.cutoff else '?'}"
                )
                break
            if len(items) < PAGE_SIZE:
                break
            page_delay()


def collect_via_ui_next(page, collector: RefundCollector) -> None:
    log("UI Next pagination...")
    max_pages = MAX_UI_PAGES
    # Recent mode: fewer UI pages needed once API already hit the cutoff
    if collector.mode == "recent":
        max_pages = min(MAX_UI_PAGES, 15)

    for page_no in range(1, max_pages + 1):
        flat: list[dict] = []
        if mtop_available(page):
            resp = call_mtop(
                page,
                LIST_API,
                {
                    "pageNo": page_no,
                    "shopName": "",
                    "reverseStatus": 1,
                    "tradeOrderId": "",
                    "size": PAGE_SIZE,
                    "sortOrder": "DESC",
                    "shipTo": "US",
                },
            )
            items = extract_records_from_payload(resp)
            flat = [flatten_record(x) for x in items]
            collector.add_payload(resp, source=f"ui-mtop:{page_no}")
        log(f"UI page {page_no} unique={len(collector.unique_rows())}")

        if _should_stop_recent_page(flat, collector.cutoff, collector.mode):
            log(
                f"Stop UI paging: page older than cutoff "
                f"{collector.cutoff.date().isoformat() if collector.cutoff else '?'}"
            )
            break

        next_btn = None
        for sel in (
            "button.next-pagination-item.next-next",
            "button.next-next",
            "button[aria-label*='Next page' i]",
            "button:has-text('Next')",
        ):
            try:
                loc = page.locator(sel).first
                if loc.count() and loc.is_visible():
                    cls = (loc.get_attribute("class") or "").lower()
                    if "disabled" in cls:
                        continue
                    if loc.get_attribute("disabled") is not None:
                        continue
                    next_btn = loc
                    break
            except Exception:
                continue
        if not next_btn:
            log("No Next button - done.")
            break
        try:
            next_btn.click(timeout=5000)
        except Exception as e:
            log(f"Next failed: {e}")
            break
        page_delay()


def persist_refunds(rows: list[dict]) -> None:
    ensure_data_dir()
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    fields = [
        "refund_id",
        "order_id",
        "status",
        "refund_amount",
        "currency",
        "reason",
        "shop",
        "created_at",
        "product_titles",
        "product_count",
        "products_json",
        "raw_json",
    ]
    csv_path = OUT_DIR / "refunds.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    save_json(OUT_DIR / "refunds.json", rows)
    log(f"Wrote {csv_path} ({len(rows)} rows)")

    conn = connect()
    ensure_schema(conn)
    inserted = 0
    for r in rows:
        amount = r.get("refund_amount")
        try:
            amount_f = float(amount) if amount not in (None, "") else None
        except Exception:
            amount_f = None
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO refunds (
                refund_id, order_id, status, refund_amount, currency, reason, shop,
                created_at, product_titles, product_count, products_json, raw_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                r.get("refund_id") or "",
                r.get("order_id") or "",
                r.get("status") or "",
                amount_f,
                r.get("currency") or "USD",
                r.get("reason") or "",
                r.get("shop") or "",
                r.get("created_at") or "",
                r.get("product_titles") or "",
                r.get("product_count") or 0,
                r.get("products_json") or "[]",
                r.get("raw_json") or "{}",
            ),
        )
        inserted += cur.rowcount

    conn.execute(
        """
        UPDATE orders
        SET refund_amount_total = (
            SELECT ROUND(SUM(COALESCE(refund_amount, 0)), 2)
            FROM refunds rf
            WHERE rf.order_id = orders.order_id
        )
        WHERE order_id IN (
            SELECT DISTINCT order_id FROM refunds WHERE IFNULL(order_id, '') != ''
        )
        """
    )
    conn.commit()
    total = conn.execute("SELECT COUNT(*) FROM refunds").fetchone()[0]
    conn.close()
    log(f"DB refunds: +{inserted} new inserts, total rows={total}")
    log(f"DB: {DB_PATH}")


def run(
    *,
    auto_login: bool = False,
    headless: bool = False,
    profile: str | None = None,
    timeout_sec: int = LOGIN_WAIT_SEC,
    mode: str = "recent",
    days: int = 30,
) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise SystemExit(
            "Install Playwright:\n"
            "  py -3.12 -m pip install playwright\n"
            "  py -3.12 -m playwright install chromium"
        ) from e

    mode = (mode or "recent").strip().lower()
    if mode not in ("recent", "all"):
        mode = "recent"
    days = max(1, int(days or 30))
    cutoff = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    # inclusive window: today going back (days-1) calendar days ≈ past month when days=30
    cutoff = cutoff - timedelta(days=days - 1)
    if mode != "recent":
        cutoff = None  # type: ignore[assignment]

    ensure_data_dir()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    profile_dir = resolve_profile_dir(profile)
    collector = RefundCollector(mode=mode, cutoff=cutoff)

    with sync_playwright() as p:
        context, page = launch_context(
            p, profile_dir=profile_dir, headless=headless
        )

        log("")
        log("Refund scraper login mode:")
        if auto_login:
            log("  --auto-login: will try .env email/password, then wait for CAPTCHA")
        else:
            log("  MANUAL (default): you sign in in Chrome; most reliable")
            log("  Tip: after one successful login, re-runs reuse the same profile")
        log(f"  Profile: {profile_dir}")
        if mode == "recent":
            log(f"  Mode: recent (past {days} day(s), cutoff {cutoff.date().isoformat()})")
            log("         stops paging when older refunds appear")
        else:
            log("  Mode: all (entire refunds list refresh)")
        log("")

        ok = ensure_on_page(
            page,
            REFUND_URL,
            markers=REFUND_MARKERS,
            html_markers=REFUND_HTML_MARKERS,
            auto_login=auto_login,
            timeout_sec=timeout_sec,
            description="AliExpress Returns / Refunds page",
        )
        if not ok:
            try:
                shot = OUT_DIR / "login_failed.png"
                page.screenshot(path=str(shot), full_page=False)
                (OUT_DIR / "login_failed.html").write_text(
                    page.content(), encoding="utf-8"
                )
                log(f"Saved debug: {shot}")
            except Exception:
                pass
            context.close()
            raise SystemExit(
                "Could not reach the refunds page while logged in.\n"
                "  • Run again and complete login in the browser window\n"
                "  • Or: py -3.12 scrape_refunds.py --auto-login\n"
                "  • Or reuse orders profile if already logged in there"
            )

        # Extra settle — SPA hydration after login
        human_delay(2.0, 4.0)
        try:
            page.goto(REFUND_URL, wait_until="domcontentloaded", timeout=60000)
            human_delay(2.0, 3.5)
        except Exception:
            pass

        # Abort early if still on login
        from browser_session import is_login_url

        if is_login_url(page.url):
            context.close()
            raise SystemExit(
                "Still on login page after wait. Log in manually, then re-run:\n"
                "  py -3.12 scrape_refunds.py"
            )

        log(f"Logged-in URL: {page.url}")
        select_all_and_search(page, collector)
        collect_via_api(page, collector)
        collect_via_ui_next(page, collector)

        try:
            (OUT_DIR / "refund_dom.html").write_text(page.content(), encoding="utf-8")
            page.screenshot(path=str(OUT_DIR / "refund_final.png"), full_page=False)
        except Exception:
            pass

        context.close()

    rows = collector.unique_rows()
    # Safety net filter (in case network search added older rows before stop)
    if mode == "recent" and cutoff is not None:
        rows, extra_skip = filter_rows_by_cutoff(rows, cutoff)
        collector.skipped_old += extra_skip

    log(f"Unique refund rows: {len(rows)}")
    if mode == "recent":
        log(f"Skipped older than cutoff: {collector.skipped_old}")
    if not rows:
        log(
            "WARNING: 0 refunds collected. Usually means login/session failed "
            "or AliExpress blocked the API. Check data/scrape_raw/refunds/refund_dom.html"
        )

    summary = {
        "scraped_at": datetime.now().isoformat(),
        "mode": mode,
        "days": days if mode == "recent" else None,
        "cutoff": cutoff.date().isoformat() if mode == "recent" and cutoff else None,
        "rows": len(rows),
        "skipped_old": collector.skipped_old if mode == "recent" else 0,
        "db": str(DB_PATH),
    }
    save_json(OUT_DIR / "last_refund_scrape_summary.json", summary)

    persist_refunds(rows)
    log("=== Refund scrape complete ===")
    log(f"Mode: {mode}" + (f" (past {days} days)" if mode == "recent" else " (entire list)"))
    log(f"This run: {len(rows)} refunds upserted")
    log("Done. Refresh the app Refunds tab.")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Slow AliExpress refunds scraper (default: past month only)"
    )
    scope = ap.add_mutually_exclusive_group()
    scope.add_argument(
        "--recent",
        action="store_true",
        help="Only past N days (DEFAULT). Stops paging when older refunds appear.",
    )
    scope.add_argument(
        "--all",
        action="store_true",
        help="Entire refunds list refresh (every status/page until empty)",
    )
    ap.add_argument(
        "--days",
        type=int,
        default=30,
        help="With --recent (default mode): day window ending today (default 30)",
    )
    ap.add_argument(
        "--auto-login",
        action="store_true",
        help="Fill .env email/password (CAPTCHA still manual). Default is full manual login.",
    )
    ap.add_argument(
        "--headless",
        action="store_true",
        help="Not recommended — login/CAPTCHA needs a visible browser",
    )
    ap.add_argument(
        "--profile",
        type=str,
        default="",
        help="Chrome profile dir (default: shared / reuse orders profile)",
    )
    ap.add_argument(
        "--timeout",
        type=int,
        default=LOGIN_WAIT_SEC,
        help=f"Seconds to wait for manual login (default {LOGIN_WAIT_SEC})",
    )
    # Back-compat: old flag ignored (manual wait is always on unless already logged in)
    ap.add_argument("--no-login-wait", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    if args.headless:
        log("WARNING: headless often fails login/CAPTCHA. Prefer a visible window.")

    mode = "all" if args.all else "recent"

    run(
        auto_login=args.auto_login,
        headless=args.headless,
        profile=args.profile or None,
        timeout_sec=args.timeout,
        mode=mode,
        days=args.days,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
