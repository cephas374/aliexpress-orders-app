"""
Shared scrape utilities: env credentials + human-like delays.

AliExpress actively checks for automation. Prefer:
  - headed browser + persistent profile (cookies/session)
  - random delays between actions and pages
  - manual CAPTCHA / 2FA when prompted
  - never hardcode passwords in source
"""
from __future__ import annotations

import random
import sys
import time

from config import (
    ALIEXPRESS_EMAIL,
    ALIEXPRESS_PASSWORD,
    SCRAPE_DELAY_MAX,
    SCRAPE_DELAY_MIN,
    SCRAPE_PAGE_DELAY_MAX,
    SCRAPE_PAGE_DELAY_MIN,
)


def safe_print(msg: str) -> None:
    """Print safely on Windows cp1252 consoles / redirected log files."""
    text = str(msg)
    # Normalize common unicode that breaks cp1252 logs
    text = (
        text.replace("\u2192", "->")
        .replace("\u2190", "<-")
        .replace("\u2014", "-")
        .replace("\u2013", "-")
        .replace("\u2026", "...")
    )
    try:
        stream = sys.stdout
        enc = getattr(stream, "encoding", None) or "utf-8"
        # Write via buffer so we fully control encoding errors
        if hasattr(stream, "buffer"):
            stream.buffer.write((text + "\n").encode(enc, errors="replace"))
            stream.buffer.flush()
        else:
            print(text.encode(enc, errors="replace").decode(enc, errors="replace"), flush=True)
    except Exception:
        try:
            print(text.encode("ascii", errors="replace").decode("ascii"), flush=True)
        except Exception:
            pass


def credentials() -> tuple[str, str]:
    if not ALIEXPRESS_EMAIL or not ALIEXPRESS_PASSWORD:
        raise SystemExit(
            "Set ALIEXPRESS_EMAIL and ALIEXPRESS_PASSWORD environment variables "
            "(see .env.example). Do not commit secrets."
        )
    return ALIEXPRESS_EMAIL, ALIEXPRESS_PASSWORD


def human_delay(min_s: float | None = None, max_s: float | None = None) -> float:
    lo = SCRAPE_DELAY_MIN if min_s is None else min_s
    hi = SCRAPE_DELAY_MAX if max_s is None else max_s
    if hi < lo:
        lo, hi = hi, lo
    sec = random.uniform(lo, hi)
    time.sleep(sec)
    return sec


def page_delay() -> float:
    """Longer pause between list pages / major navigations."""
    return human_delay(SCRAPE_PAGE_DELAY_MIN, SCRAPE_PAGE_DELAY_MAX)


def jitter_ms(min_ms: int = 80, max_ms: int = 350) -> None:
    time.sleep(random.uniform(min_ms, max_ms) / 1000.0)
