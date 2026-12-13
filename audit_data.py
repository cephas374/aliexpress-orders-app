"""
Audit AliExpress SQLite data and produce a verification pack.

What this does:
  1) Integrity checks (orphans, nulls, totals, date formats, duplicates)
  2) Consistency checks (item_count, refund totals, line totals)
  3) Builds a manual double-check list with AliExpress URLs
  4) Optional lightweight HTTP probe of sample order/product URLs
     (public page reachability only — does not log in)

Usage:
  py -3.12 audit_data.py
  py -3.12 audit_data.py --probe --sample 25
  py -3.12 audit_data.py --no-probe --out data/audits
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from config import DB_PATH, DATA_DIR, ensure_data_dir
from db import connect, ensure_schema

ORDER_URL = "https://www.aliexpress.com/p/order/detail.html?orderId={order_id}"
ORDER_LIST_URL = "https://www.aliexpress.com/p/order/index.html"
REFUND_LIST_URL = "https://www.aliexpress.com/p/refund-dispute/list.html"


@dataclass
class Finding:
    severity: str  # critical | warning | info
    code: str
    message: str
    count: int = 0
    samples: list = field(default_factory=list)


def money(v) -> str:
    if v is None:
        return "—"
    try:
        return f"${float(v):,.2f}"
    except Exception:
        return str(v)


def rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    return list(conn.execute(sql, params).fetchall())


def one(conn: sqlite3.Connection, sql: str, params: tuple = ()):
    r = conn.execute(sql, params).fetchone()
    return r[0] if r is not None else None


def sample_dicts(rs: list[sqlite3.Row], limit: int = 8) -> list[dict]:
    out = []
    for r in rs[:limit]:
        out.append({k: r[k] for k in r.keys()})
    return out


def run_integrity(conn: sqlite3.Connection) -> list[Finding]:
    findings: list[Finding] = []

    n_orders = one(conn, "SELECT COUNT(*) FROM orders")
    n_items = one(conn, "SELECT COUNT(*) FROM items")
    n_refunds = one(conn, "SELECT COUNT(*) FROM refunds")
    findings.append(
        Finding(
            "info",
            "COUNTS",
            f"Database row counts: orders={n_orders}, items={n_items}, refunds={n_refunds}",
            count=int(n_orders or 0),
        )
    )

    # Orphan items
    orphan_items = rows(
        conn,
        """
        SELECT i.id, i.order_id, i.title
        FROM items i
        LEFT JOIN orders o ON o.order_id = i.order_id
        WHERE o.order_id IS NULL
        LIMIT 50
        """,
    )
    if orphan_items:
        findings.append(
            Finding(
                "critical",
                "ORPHAN_ITEMS",
                "Items reference order_ids that are missing from orders",
                count=one(
                    conn,
                    """
                    SELECT COUNT(*) FROM items i
                    LEFT JOIN orders o ON o.order_id=i.order_id
                    WHERE o.order_id IS NULL
                    """,
                )
                or 0,
                samples=sample_dicts(orphan_items),
            )
        )
    else:
        findings.append(
            Finding("info", "ORPHAN_ITEMS", "No orphan items (all items link to an order)", 0)
        )

    # Orphan refunds — common if refund scrape is ahead of order scrape
    orphan_refunds = rows(
        conn,
        """
        SELECT r.id, r.order_id, r.refund_amount, r.status, r.created_at
        FROM refunds r
        LEFT JOIN orders o ON o.order_id = r.order_id
        WHERE o.order_id IS NULL
        ORDER BY r.created_at DESC
        LIMIT 50
        """,
    )
    n_orphan_refunds = one(
        conn,
        """
        SELECT COUNT(*) FROM refunds r
        LEFT JOIN orders o ON o.order_id=r.order_id
        WHERE o.order_id IS NULL
        """,
    ) or 0
    if n_orphan_refunds:
        findings.append(
            Finding(
                "warning",
                "ORPHAN_REFUNDS",
                "Refunds reference order_ids not present in orders — re-scrape those orders on AliExpress",
                count=int(n_orphan_refunds),
                samples=sample_dicts(orphan_refunds),
            )
        )
    else:
        findings.append(
            Finding("info", "ORPHAN_REFUNDS", "No orphan refunds", 0)
        )

    # Missing core fields
    checks = [
        (
            "warning",
            "MISSING_ORDER_DATE",
            "Orders missing order_date",
            "SELECT order_id, status, order_total FROM orders WHERE order_date IS NULL OR TRIM(order_date)='' LIMIT 30",
            "SELECT COUNT(*) FROM orders WHERE order_date IS NULL OR TRIM(order_date)=''",
        ),
        (
            "warning",
            "MISSING_ORDER_TOTAL",
            "Orders missing order_total",
            "SELECT order_id, order_date, status FROM orders WHERE order_total IS NULL LIMIT 30",
            "SELECT COUNT(*) FROM orders WHERE order_total IS NULL",
        ),
        (
            "warning",
            "MISSING_DETAIL_URL",
            "Orders missing detail_url (harder to verify on AliExpress)",
            "SELECT order_id, order_date, status FROM orders WHERE detail_url IS NULL OR TRIM(detail_url)='' LIMIT 30",
            "SELECT COUNT(*) FROM orders WHERE detail_url IS NULL OR TRIM(detail_url)=''",
        ),
        (
            "info",
            "MISSING_ITEM_TITLE",
            "Items missing title",
            "SELECT id, order_id, product_id FROM items WHERE title IS NULL OR TRIM(title)='' LIMIT 30",
            "SELECT COUNT(*) FROM items WHERE title IS NULL OR TRIM(title)=''",
        ),
        (
            "info",
            "MISSING_PRODUCT_URL",
            "Items missing product_url",
            "SELECT id, order_id, title FROM items WHERE product_url IS NULL OR TRIM(product_url)='' LIMIT 30",
            "SELECT COUNT(*) FROM items WHERE product_url IS NULL OR TRIM(product_url)=''",
        ),
        (
            "info",
            "MISSING_UNIT_PRICE",
            "Items missing unit_price",
            "SELECT id, order_id, title FROM items WHERE unit_price IS NULL LIMIT 30",
            "SELECT COUNT(*) FROM items WHERE unit_price IS NULL",
        ),
        (
            "warning",
            "ORDERS_WITHOUT_ITEMS",
            "Orders with zero line items",
            "SELECT o.order_id, o.order_date, o.order_total, o.status FROM orders o WHERE NOT EXISTS (SELECT 1 FROM items i WHERE i.order_id=o.order_id) LIMIT 30",
            "SELECT COUNT(*) FROM orders o WHERE NOT EXISTS (SELECT 1 FROM items i WHERE i.order_id=o.order_id)",
        ),
    ]
    for sev, code, msg, sample_sql, count_sql in checks:
        cnt = int(one(conn, count_sql) or 0)
        samples = sample_dicts(rows(conn, sample_sql)) if cnt else []
        findings.append(
            Finding(
                sev if cnt else "info",
                code,
                msg if cnt else f"OK: {msg} (0)",
                count=cnt,
                samples=samples,
            )
        )

    # Duplicate order_ids (should be PK)
    dup_orders = int(
        one(
            conn,
            "SELECT COUNT(*) FROM (SELECT order_id FROM orders GROUP BY order_id HAVING COUNT(*)>1)",
        )
        or 0
    )
    findings.append(
        Finding(
            "critical" if dup_orders else "info",
            "DUP_ORDERS",
            "Duplicate order_id rows" if dup_orders else "No duplicate order_ids",
            count=dup_orders,
        )
    )

    # Date format sanity
    bad_dates = rows(
        conn,
        """
        SELECT order_id, order_date FROM orders
        WHERE order_date IS NOT NULL AND TRIM(order_date) != ''
          AND order_date NOT GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
        LIMIT 40
        """,
    )
    n_bad_dates = int(
        one(
            conn,
            """
            SELECT COUNT(*) FROM orders
            WHERE order_date IS NOT NULL AND TRIM(order_date) != ''
              AND order_date NOT GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
            """,
        )
        or 0
    )
    findings.append(
        Finding(
            "warning" if n_bad_dates else "info",
            "BAD_DATE_FORMAT",
            "Orders with non ISO-like order_date (expected YYYY-MM-DD…)"
            if n_bad_dates
            else "All order_date values look ISO-like",
            count=n_bad_dates,
            samples=sample_dicts(bad_dates),
        )
    )

    # Future dates (beyond tomorrow UTC)
    future = rows(
        conn,
        """
        SELECT order_id, order_date, status, order_total
        FROM orders
        WHERE order_date > date('now', '+1 day')
        ORDER BY order_date DESC
        LIMIT 30
        """,
    )
    n_future = int(
        one(conn, "SELECT COUNT(*) FROM orders WHERE order_date > date('now', '+1 day')")
        or 0
    )
    findings.append(
        Finding(
            "warning" if n_future else "info",
            "FUTURE_ORDERS",
            "Orders dated in the future" if n_future else "No future-dated orders",
            count=n_future,
            samples=sample_dicts(future),
        )
    )

    return findings


def run_consistency(conn: sqlite3.Connection) -> list[Finding]:
    findings: list[Finding] = []

    # item_count vs actual
    mismatch = rows(
        conn,
        """
        SELECT o.order_id, o.item_count AS stored_count, COUNT(i.id) AS actual_count,
               o.order_date, o.order_total
        FROM orders o
        LEFT JOIN items i ON i.order_id = o.order_id
        GROUP BY o.order_id
        HAVING COALESCE(o.item_count, 0) != COUNT(i.id)
        ORDER BY ABS(COALESCE(o.item_count,0) - COUNT(i.id)) DESC
        LIMIT 40
        """,
    )
    n_mismatch = int(
        one(
            conn,
            """
            SELECT COUNT(*) FROM (
              SELECT o.order_id FROM orders o
              LEFT JOIN items i ON i.order_id=o.order_id
              GROUP BY o.order_id
              HAVING COALESCE(o.item_count,0) != COUNT(i.id)
            )
            """,
        )
        or 0
    )
    findings.append(
        Finding(
            "warning" if n_mismatch else "info",
            "ITEM_COUNT_MISMATCH",
            "orders.item_count does not match COUNT(items)"
            if n_mismatch
            else "orders.item_count matches actual item rows",
            count=n_mismatch,
            samples=sample_dicts(mismatch),
        )
    )

    # refund_amount_total vs sum(refunds)
    refund_mismatch = rows(
        conn,
        """
        SELECT o.order_id,
               COALESCE(o.refund_amount_total, 0) AS stored_refund,
               COALESCE(s.refund_sum, 0) AS refund_sum,
               ROUND(COALESCE(o.refund_amount_total,0) - COALESCE(s.refund_sum,0), 2) AS delta,
               o.order_date
        FROM orders o
        LEFT JOIN (
          SELECT order_id, SUM(refund_amount) AS refund_sum
          FROM refunds GROUP BY order_id
        ) s ON s.order_id = o.order_id
        WHERE ABS(COALESCE(o.refund_amount_total,0) - COALESCE(s.refund_sum,0)) > 0.02
           OR (s.refund_sum IS NOT NULL AND o.refund_amount_total IS NULL)
        ORDER BY ABS(COALESCE(o.refund_amount_total,0) - COALESCE(s.refund_sum,0)) DESC
        LIMIT 40
        """,
    )
    n_ref_mm = int(
        one(
            conn,
            """
            SELECT COUNT(*) FROM orders o
            LEFT JOIN (
              SELECT order_id, SUM(refund_amount) AS refund_sum
              FROM refunds GROUP BY order_id
            ) s ON s.order_id = o.order_id
            WHERE ABS(COALESCE(o.refund_amount_total,0) - COALESCE(s.refund_sum,0)) > 0.02
               OR (s.refund_sum IS NOT NULL AND o.refund_amount_total IS NULL)
            """,
        )
        or 0
    )
    findings.append(
        Finding(
            "warning" if n_ref_mm else "info",
            "REFUND_TOTAL_MISMATCH",
            "orders.refund_amount_total differs from SUM(refunds.refund_amount) or is NULL while refunds exist"
            if n_ref_mm
            else "Refund totals consistent with refund rows",
            count=n_ref_mm,
            samples=sample_dicts(refund_mismatch),
        )
    )

    # Line total vs unit_price * qty (when both present)
    line_bad = rows(
        conn,
        """
        SELECT id, order_id, title, unit_price, qty, line_total,
               ROUND(unit_price * COALESCE(qty,1), 2) AS expected
        FROM items
        WHERE unit_price IS NOT NULL AND line_total IS NOT NULL
          AND ABS(line_total - (unit_price * COALESCE(qty,1))) > 0.05
        LIMIT 40
        """,
    )
    n_line = int(
        one(
            conn,
            """
            SELECT COUNT(*) FROM items
            WHERE unit_price IS NOT NULL AND line_total IS NOT NULL
              AND ABS(line_total - (unit_price * COALESCE(qty,1))) > 0.05
            """,
        )
        or 0
    )
    findings.append(
        Finding(
            "info" if n_line else "info",
            "LINE_TOTAL_VS_UNIT",
            "Items where line_total differs from unit_price×qty by >$0.05 (coupons/tax OK)"
            if n_line
            else "All line_totals match unit_price×qty within $0.05",
            count=n_line,
            samples=sample_dicts(line_bad),
        )
    )

    # Order total vs sum of line totals (can legitimately differ — shipping/discounts)
    order_vs_lines = rows(
        conn,
        """
        SELECT o.order_id, o.order_date, o.order_total,
               ROUND(COALESCE(SUM(i.line_total),0),2) AS items_sum,
               ROUND(o.order_total - COALESCE(SUM(i.line_total),0),2) AS delta,
               COUNT(i.id) AS n_items
        FROM orders o
        JOIN items i ON i.order_id = o.order_id
        WHERE o.order_total IS NOT NULL
        GROUP BY o.order_id
        HAVING ABS(o.order_total - COALESCE(SUM(i.line_total),0)) > 1.0
        ORDER BY ABS(o.order_total - COALESCE(SUM(i.line_total),0)) DESC
        LIMIT 40
        """,
    )
    n_ovl = int(
        one(
            conn,
            """
            SELECT COUNT(*) FROM (
              SELECT o.order_id
              FROM orders o
              JOIN items i ON i.order_id = o.order_id
              WHERE o.order_total IS NOT NULL
              GROUP BY o.order_id
              HAVING ABS(o.order_total - COALESCE(SUM(i.line_total),0)) > 1.0
            )
            """,
        )
        or 0
    )
    findings.append(
        Finding(
            "info",
            "ORDER_VS_LINE_SUM",
            "Orders where |order_total − Σ line_total| > $1 (shipping/discounts common — spot-check large deltas)",
            count=n_ovl,
            samples=sample_dicts(order_vs_lines),
        )
    )

    # Suspicious: refund amount > order total * 1.5
    over_refund = rows(
        conn,
        """
        SELECT o.order_id, o.order_total,
               COALESCE(SUM(r.refund_amount),0) AS refund_sum,
               o.order_date
        FROM orders o
        JOIN refunds r ON r.order_id = o.order_id
        GROUP BY o.order_id
        HAVING o.order_total IS NOT NULL
           AND COALESCE(SUM(r.refund_amount),0) > o.order_total * 1.5 + 0.5
        ORDER BY refund_sum DESC
        LIMIT 30
        """,
    )
    n_or = int(
        one(
            conn,
            """
            SELECT COUNT(*) FROM (
              SELECT o.order_id
              FROM orders o
              JOIN refunds r ON r.order_id = o.order_id
              GROUP BY o.order_id
              HAVING o.order_total IS NOT NULL
                 AND COALESCE(SUM(r.refund_amount),0) > o.order_total * 1.5 + 0.5
            )
            """,
        )
        or 0
    )
    findings.append(
        Finding(
            "warning" if n_or else "info",
            "REFUND_EXCEEDS_ORDER",
            "Orders where refund sum > 1.5× order_total (verify multi-line refunds / partials)"
            if n_or
            else "No refunds exceeding 1.5× order total",
            count=n_or,
            samples=sample_dicts(over_refund),
        )
    )

    # Completeness distribution
    completeness = rows(
        conn,
        """
        SELECT COALESCE(NULLIF(TRIM(completeness),''),'(blank)') AS completeness,
               COUNT(*) AS n
        FROM orders
        GROUP BY 1
        ORDER BY n DESC
        """,
    )
    findings.append(
        Finding(
            "info",
            "COMPLETENESS",
            "Order completeness field distribution",
            count=sum(int(r["n"]) for r in completeness),
            samples=sample_dicts(completeness, 20),
        )
    )

    # Category coverage
    uncat = int(
        one(
            conn,
            """
            SELECT COUNT(*) FROM items
            WHERE category IS NULL OR TRIM(category)=''
               OR category IN ('Unknown / Uncategorized','Other')
            """,
        )
        or 0
    )
    findings.append(
        Finding(
            "info",
            "UNCATEGORIZED_ITEMS",
            "Items in Unknown/Other/blank category",
            count=uncat,
        )
    )

    return findings


def build_verify_samples(conn: sqlite3.Connection, sample: int) -> list[dict]:
    """
    Curated sample set for manual AliExpress double-check.
    Mix: newest, highest spend, refunded, orphan-refund orders, multi-item.
    """
    buckets: dict[str, list[sqlite3.Row]] = {}

    buckets["newest"] = rows(
        conn,
        """
        SELECT order_id, order_date, status, store, order_total, item_count,
               detail_url, refund_amount_total
        FROM orders
        ORDER BY order_date DESC, order_id DESC
        LIMIT ?
        """,
        (sample,),
    )
    buckets["highest_spend"] = rows(
        conn,
        """
        SELECT order_id, order_date, status, store, order_total, item_count,
               detail_url, refund_amount_total
        FROM orders
        WHERE order_total IS NOT NULL
        ORDER BY order_total DESC
        LIMIT ?
        """,
        (sample,),
    )
    buckets["with_refunds"] = rows(
        conn,
        """
        SELECT o.order_id, o.order_date, o.status, o.store, o.order_total, o.item_count,
               o.detail_url, o.refund_amount_total,
               (SELECT ROUND(SUM(r.refund_amount),2) FROM refunds r WHERE r.order_id=o.order_id) AS refund_sum
        FROM orders o
        WHERE EXISTS (SELECT 1 FROM refunds r WHERE r.order_id=o.order_id)
        ORDER BY refund_sum DESC
        LIMIT ?
        """,
        (sample,),
    )
    buckets["multi_item"] = rows(
        conn,
        """
        SELECT order_id, order_date, status, store, order_total, item_count,
               detail_url, refund_amount_total
        FROM orders
        WHERE COALESCE(item_count,0) >= 3
        ORDER BY item_count DESC, order_date DESC
        LIMIT ?
        """,
        (max(5, sample // 2),),
    )
    buckets["orphan_refund_orders"] = rows(
        conn,
        """
        SELECT DISTINCT r.order_id AS order_id,
               NULL AS order_date,
               NULL AS status,
               NULL AS store,
               NULL AS order_total,
               NULL AS item_count,
               NULL AS detail_url,
               ROUND(SUM(r.refund_amount),2) AS refund_amount_total
        FROM refunds r
        LEFT JOIN orders o ON o.order_id = r.order_id
        WHERE o.order_id IS NULL
        GROUP BY r.order_id
        ORDER BY refund_amount_total DESC
        LIMIT ?
        """,
        (sample,),
    )

    # Random-ish middle of history (deterministic by order_id hash-ish)
    buckets["mid_history"] = rows(
        conn,
        """
        SELECT order_id, order_date, status, store, order_total, item_count,
               detail_url, refund_amount_total
        FROM orders
        WHERE order_date BETWEEN '2020-01-01' AND '2023-12-31'
        ORDER BY order_id
        LIMIT ?
        """,
        (max(5, sample // 2),),
    )

    seen: set[str] = set()
    out: list[dict] = []
    for reason, rs in buckets.items():
        for r in rs:
            oid = str(r["order_id"])
            if oid in seen:
                # still tag reason if already present
                for row in out:
                    if row["order_id"] == oid and reason not in row["verify_reasons"]:
                        row["verify_reasons"].append(reason)
                continue
            seen.add(oid)
            detail = r["detail_url"] if "detail_url" in r.keys() else None
            if not detail:
                detail = ORDER_URL.format(order_id=oid)
            items = rows(
                conn,
                """
                SELECT id, title, display_name, qty, unit_price, line_total,
                       category, product_id, product_url
                FROM items WHERE order_id=?
                ORDER BY COALESCE(item_index,9999), id
                LIMIT 20
                """,
                (oid,),
            )
            refunds = rows(
                conn,
                """
                SELECT refund_id, status, refund_amount, created_at, reason, product_titles
                FROM refunds WHERE order_id=?
                ORDER BY created_at DESC
                LIMIT 10
                """,
                (oid,),
            )
            out.append(
                {
                    "verify_reasons": [reason],
                    "order_id": oid,
                    "order_date": r["order_date"] if "order_date" in r.keys() else None,
                    "status": r["status"] if "status" in r.keys() else None,
                    "store": r["store"] if "store" in r.keys() else None,
                    "order_total": r["order_total"] if "order_total" in r.keys() else None,
                    "item_count": r["item_count"] if "item_count" in r.keys() else len(items),
                    "refund_amount_total": r["refund_amount_total"]
                    if "refund_amount_total" in r.keys()
                    else None,
                    "detail_url": detail,
                    "aliexpress_order_url": ORDER_URL.format(order_id=oid),
                    "in_orders_table": reason != "orphan_refund_orders"
                    and one(conn, "SELECT 1 FROM orders WHERE order_id=?", (oid,)) is not None,
                    "items": [dict(i) for i in items],
                    "refunds": [dict(rf) for rf in refunds],
                    "check_list": [
                        "Open order URL while logged into the same AliExpress account",
                        "Confirm order date matches",
                        "Confirm status matches (or is a known alias)",
                        "Confirm order total matches within $0.05",
                        "Confirm each line item title / qty / price",
                        "If refunds listed, confirm refund amount & status on Refunds page",
                        "Mark PASS / FAIL / PARTIAL in verification CSV",
                    ],
                }
            )
    return out


def probe_url(url: str, timeout: float = 12.0) -> dict:
    """HEAD/GET probe — public reachability only (login pages may 302/403)."""
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml",
        },
    )
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(8000)
            text = body.decode("utf-8", errors="ignore")
            elapsed = round(time.time() - started, 2)
            return {
                "url": url,
                "ok": 200 <= resp.status < 400,
                "status": resp.status,
                "elapsed_s": elapsed,
                "looks_like_login": bool(
                    re.search(r"login|sign.?in|passport", text, re.I)
                ),
                "looks_like_order": bool(
                    re.search(r"order|Order|detail", text)
                ),
                "final_url": resp.geturl(),
                "error": None,
            }
    except urllib.error.HTTPError as e:
        return {
            "url": url,
            "ok": False,
            "status": e.code,
            "elapsed_s": round(time.time() - started, 2),
            "looks_like_login": False,
            "looks_like_order": False,
            "final_url": url,
            "error": str(e),
        }
    except Exception as e:
        return {
            "url": url,
            "ok": False,
            "status": None,
            "elapsed_s": round(time.time() - started, 2),
            "looks_like_login": False,
            "looks_like_order": False,
            "final_url": url,
            "error": str(e),
        }


def run_probes(samples: list[dict], max_probes: int, delay: float) -> list[dict]:
    results = []
    seen = set()
    for s in samples:
        if len(results) >= max_probes:
            break
        url = s.get("aliexpress_order_url") or s.get("detail_url")
        if not url or url in seen:
            continue
        seen.add(url)
        r = probe_url(url)
        r["order_id"] = s["order_id"]
        results.append(r)
        time.sleep(delay)
    return results


def summary_stats(conn: sqlite3.Connection) -> dict:
    return {
        "orders": one(conn, "SELECT COUNT(*) FROM orders"),
        "items": one(conn, "SELECT COUNT(*) FROM items"),
        "refunds": one(conn, "SELECT COUNT(*) FROM refunds"),
        "categories": one(conn, "SELECT COUNT(*) FROM categories"),
        "date_min": one(
            conn,
            "SELECT MIN(order_date) FROM orders WHERE order_date IS NOT NULL AND order_date!=''",
        ),
        "date_max": one(
            conn,
            "SELECT MAX(order_date) FROM orders WHERE order_date IS NOT NULL AND order_date!=''",
        ),
        "spend": one(conn, "SELECT ROUND(COALESCE(SUM(order_total),0),2) FROM orders"),
        "refund_sum": one(
            conn, "SELECT ROUND(COALESCE(SUM(refund_amount),0),2) FROM refunds"
        ),
        "unique_item_names": one(
            conn,
            """
            SELECT COUNT(*) FROM (
              SELECT COALESCE(NULLIF(TRIM(display_name),''), NULLIF(TRIM(title),''), '(untitled)')
              FROM items
              GROUP BY 1
            )
            """,
        ),
        "statuses": [
            dict(r)
            for r in rows(
                conn,
                """
                SELECT COALESCE(status,'(none)') AS status, COUNT(*) AS n
                FROM orders GROUP BY status ORDER BY n DESC
                """,
            )
        ],
    }


def write_markdown(
    path: Path,
    stats: dict,
    findings: list[Finding],
    samples: list[dict],
    probes: list[dict] | None,
) -> None:
    crit = [f for f in findings if f.severity == "critical"]
    warn = [f for f in findings if f.severity == "warning"]
    info = [f for f in findings if f.severity == "info"]

    lines = [
        "# AliExpress data audit",
        "",
        f"Generated: **{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}**",
        f"Database: `{DB_PATH}`",
        "",
        "## Snapshot",
        "",
        f"| Metric | Value |",
        f"|--------|-------|",
        f"| Orders | {stats['orders']} |",
        f"| Items | {stats['items']} |",
        f"| Refunds | {stats['refunds']} |",
        f"| Unique item names | {stats['unique_item_names']} |",
        f"| Date range | {stats['date_min']} → {stats['date_max']} |",
        f"| Total spend | {money(stats['spend'])} |",
        f"| Total refunds | {money(stats['refund_sum'])} |",
        "",
        "### Status mix",
        "",
    ]
    for s in stats.get("statuses") or []:
        lines.append(f"- **{s['status']}**: {s['n']}")

    lines += [
        "",
        "## Findings summary",
        "",
        f"- Critical: **{len(crit)}**",
        f"- Warning: **{len(warn)}**",
        f"- Info: **{len(info)}**",
        "",
    ]

    def section(title: str, items: list[Finding]) -> None:
        lines.append(f"## {title}")
        lines.append("")
        if not items:
            lines.append("_None._")
            lines.append("")
            return
        for f in items:
            lines.append(f"### `{f.code}` — {f.severity} (count={f.count})")
            lines.append("")
            lines.append(f.message)
            lines.append("")
            if f.samples:
                lines.append("Sample rows:")
                lines.append("")
                lines.append("```json")
                lines.append(json.dumps(f.samples[:5], indent=2, default=str)[:4000])
                lines.append("```")
                lines.append("")

    section("Critical", crit)
    section("Warnings", warn)
    section("Info", info)

    lines += [
        "## How to double-check on AliExpress",
        "",
        "1. Log into the **same account** used for scraping.",
        f"2. Order list: {ORDER_LIST_URL}",
        f"3. Refund list: {REFUND_LIST_URL}",
        "4. Open each row in `verify_samples.csv` / the table below.",
        "5. For each order confirm: **date, status, total, line items, refunds**.",
        "6. Mark `result` column: `PASS` / `FAIL` / `PARTIAL` and add notes.",
        "",
        "### Verification sample (curated)",
        "",
        "| Reasons | Order ID | Date | Status | Total | Items | Refund | AliExpress |",
        "|---------|----------|------|--------|-------|-------|--------|------------|",
    ]
    for s in samples[:60]:
        reasons = ", ".join(s["verify_reasons"])
        url = s["aliexpress_order_url"]
        lines.append(
            f"| {reasons} | `{s['order_id']}` | {s.get('order_date') or '—'} | "
            f"{s.get('status') or '—'} | {money(s.get('order_total'))} | "
            f"{s.get('item_count') or '—'} | {money(s.get('refund_amount_total'))} | "
            f"[open]({url}) |"
        )

    lines += [
        "",
        "### Per-order checklist",
        "",
        "- [ ] Order appears under the logged-in account",
        "- [ ] Date matches (timezone OK)",
        "- [ ] Status matches (wording may differ slightly)",
        "- [ ] Order total matches within $0.05",
        "- [ ] Line item count matches",
        "- [ ] Titles / qty / unit prices match (display_name may differ if renamed locally)",
        "- [ ] Refund amounts match Refunds/Disputes page when applicable",
        "",
    ]

    if probes is not None:
        lines += ["## HTTP probe results (public, no login)", ""]
        if not probes:
            lines.append("_No probes run._")
        else:
            ok_n = sum(1 for p in probes if p.get("ok"))
            lines.append(f"Probed **{len(probes)}** order URLs — HTTP success: **{ok_n}**.")
            lines.append("")
            lines.append(
                "Note: AliExpress often redirects unauthenticated requests to login; "
                "`looks_like_login=true` is expected without a session cookie. "
                "Use the manual checklist while logged in for real verification."
            )
            lines.append("")
            lines.append("| Order ID | HTTP | Login page? | Elapsed | Error |")
            lines.append("|----------|------|-------------|---------|-------|")
            for p in probes:
                lines.append(
                    f"| `{p.get('order_id')}` | {p.get('status')} | "
                    f"{p.get('looks_like_login')} | {p.get('elapsed_s')}s | "
                    f"{p.get('error') or ''} |"
                )
        lines.append("")

    lines += [
        "## Recommended follow-ups",
        "",
        "1. Re-scrape **orphan refund** order IDs into `orders`/`items`.",
        "2. Recompute `orders.refund_amount_total` from `refunds` if NULLs remain.",
        "3. Spot-check **ORDER_VS_LINE_SUM** outliers (shipping/coupons vs missing lines).",
        "4. For FAIL rows: re-export that order from AliExpress and re-import.",
        "5. Keep scrape delays high (`scrape_helpers`) — bot checks will throttle aggressive runs.",
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


def write_verify_csv(path: Path, samples: list[dict]) -> None:
    fields = [
        "result",
        "notes",
        "verify_reasons",
        "order_id",
        "order_date",
        "status",
        "store",
        "order_total",
        "item_count",
        "refund_amount_total",
        "in_orders_table",
        "aliexpress_order_url",
        "item_titles",
        "item_prices",
        "refund_statuses",
    ]
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for s in samples:
            titles = " | ".join(
                (i.get("display_name") or i.get("title") or "")[:80]
                for i in s.get("items") or []
            )
            prices = " | ".join(
                f"{i.get('qty')}@{i.get('unit_price')}" for i in s.get("items") or []
            )
            rstat = " | ".join(
                f"{r.get('status')}:{r.get('refund_amount')}"
                for r in s.get("refunds") or []
            )
            w.writerow(
                {
                    "result": "",
                    "notes": "",
                    "verify_reasons": ";".join(s.get("verify_reasons") or []),
                    "order_id": s.get("order_id"),
                    "order_date": s.get("order_date"),
                    "status": s.get("status"),
                    "store": s.get("store"),
                    "order_total": s.get("order_total"),
                    "item_count": s.get("item_count"),
                    "refund_amount_total": s.get("refund_amount_total"),
                    "in_orders_table": s.get("in_orders_table"),
                    "aliexpress_order_url": s.get("aliexpress_order_url"),
                    "item_titles": titles,
                    "item_prices": prices,
                    "refund_statuses": rstat,
                }
            )


def write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Audit AliExpress SQLite data")
    p.add_argument("--sample", type=int, default=15, help="Samples per verification bucket")
    p.add_argument("--probe", action="store_true", help="HTTP-probe sample order URLs")
    p.add_argument("--no-probe", action="store_true", help="Skip HTTP probes (default)")
    p.add_argument("--probe-count", type=int, default=10, help="Max URLs to probe")
    p.add_argument("--probe-delay", type=float, default=2.0, help="Seconds between probes")
    p.add_argument(
        "--out",
        type=str,
        default="",
        help="Output directory (default: data/audits/<timestamp>)",
    )
    args = p.parse_args(argv)

    if not DB_PATH.exists():
        print(f"Database not found: {DB_PATH}", file=sys.stderr)
        print("Run: py -3.12 build_sqlite.py", file=sys.stderr)
        return 1

    ensure_data_dir()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out) if args.out else (DATA_DIR / "audits" / stamp)
    out_dir.mkdir(parents=True, exist_ok=True)

    conn = connect()
    ensure_schema(conn)

    print(f"Auditing {DB_PATH}")
    stats = summary_stats(conn)
    findings = run_integrity(conn) + run_consistency(conn)
    samples = build_verify_samples(conn, sample=max(5, args.sample))
    conn.close()

    do_probe = args.probe and not args.no_probe
    probes = run_probes(samples, args.probe_count, args.probe_delay) if do_probe else None

    md_path = out_dir / "AUDIT_REPORT.md"
    csv_path = out_dir / "verify_samples.csv"
    json_path = out_dir / "audit_summary.json"
    samples_path = out_dir / "verify_samples.json"

    write_markdown(md_path, stats, findings, samples, probes)
    write_verify_csv(csv_path, samples)
    write_json(samples_path, samples)
    write_json(
        json_path,
        {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "db": str(DB_PATH),
            "stats": stats,
            "findings": [asdict(f) for f in findings],
            "sample_count": len(samples),
            "probes": probes,
            "paths": {
                "report": str(md_path),
                "verify_csv": str(csv_path),
                "verify_json": str(samples_path),
            },
        },
    )

    crit = sum(1 for f in findings if f.severity == "critical")
    warn = sum(1 for f in findings if f.severity == "warning" and f.count)
    print()
    print(f"Orders={stats['orders']}  Items={stats['items']}  Refunds={stats['refunds']}")
    print(f"Spend={money(stats['spend'])}  Refunds sum={money(stats['refund_sum'])}")
    print(f"Critical findings: {crit}  Warnings with count>0: {warn}")
    print()
    for f in findings:
        if f.severity in ("critical", "warning") and (f.count or f.severity == "critical"):
            print(f"  [{f.severity.upper()}] {f.code}: {f.message} (n={f.count})")
    print()
    print(f"Report:  {md_path}")
    print(f"Verify:  {csv_path}")
    print(f"JSON:    {json_path}")
    print()
    print("Manual double-check:")
    print(f"  1) Log into AliExpress")
    print(f"  2) Open verify_samples.csv and click aliexpress_order_url cells")
    print(f"  3) Fill result=PASS/FAIL/PARTIAL + notes")
    return 1 if crit else 0


if __name__ == "__main__":
    raise SystemExit(main())
