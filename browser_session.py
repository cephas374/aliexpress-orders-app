"""
Shared Playwright browser session + login helpers for AliExpress scrapers.

Design goals:
  - Prefer a **shared persistent profile** so one login covers orders + refunds.
  - Default is **manual login** (most reliable with CAPTCHA / 2FA).
  - Optional --auto-login fills .env credentials, never forces past CAPTCHA.
  - Never continue scraping until target page markers are visible.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Callable

from config import ALIEXPRESS_EMAIL, ALIEXPRESS_PASSWORD, DATA_DIR
from scrape_helpers import human_delay

# Shared profile: one Chrome profile for all AliExpress scrapers
DEFAULT_PROFILE_DIR = DATA_DIR / "_pw_aliexpress_profile"
# Legacy profiles (optional reuse)
LEGACY_ORDERS_PROFILE = DATA_DIR / "_pw_orders_profile"
LEGACY_REFUND_PROFILE = DATA_DIR / "_pw_refund_profile"

LOGIN_URL = "https://www.aliexpress.com/p/ug-login-page/login.html"


def log(msg: str) -> None:
    from scrape_helpers import safe_print

    safe_print(msg)


def is_login_url(url: str | None) -> bool:
    u = (url or "").lower()
    return any(
        x in u
        for x in (
            "login",
            "passport",
            "join/buyer",
            "xman/account",
            "accounts.google",
            "signin",
        )
    )


def resolve_profile_dir(explicit: str | Path | None = None) -> Path:
    """
    Profile priority:
      1) explicit path / env
      2) shared _pw_aliexpress_profile if it exists
      3) legacy orders profile if it exists (already logged in)
      4) shared path (create new)
    """
    import os

    if explicit:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get("ALIEXPRESS_BROWSER_PROFILE", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    if DEFAULT_PROFILE_DIR.exists():
        return DEFAULT_PROFILE_DIR
    if LEGACY_ORDERS_PROFILE.exists():
        log(f"Reusing orders browser profile: {LEGACY_ORDERS_PROFILE}")
        return LEGACY_ORDERS_PROFILE
    if LEGACY_REFUND_PROFILE.exists():
        log(f"Reusing refund browser profile: {LEGACY_REFUND_PROFILE}")
        return LEGACY_REFUND_PROFILE
    return DEFAULT_PROFILE_DIR


def launch_context(playwright, *, profile_dir: Path, headless: bool = False):
    profile_dir.mkdir(parents=True, exist_ok=True)
    log(f"Browser profile: {profile_dir}")
    context = playwright.chromium.launch_persistent_context(
        user_data_dir=str(profile_dir),
        headless=headless,
        viewport={"width": 1440, "height": 960},
        locale="en-US",
        args=[
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
        ],
        ignore_default_args=["--enable-automation"],
    )
    # Reduce webdriver fingerprint a bit
    try:
        context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
    except Exception:
        pass
    page = context.pages[0] if context.pages else context.new_page()
    return context, page


def try_autofill_login(page, *, force: bool = False) -> bool:
    """
    Best-effort fill of AliExpress multi-step login.
    Returns True if it interacted with any fields.
    """
    email = ALIEXPRESS_EMAIL
    password = ALIEXPRESS_PASSWORD
    if not email and not password:
        log("No ALIEXPRESS_EMAIL / PASSWORD in .env - log in manually.")
        return False
    if not force:
        # Only auto-fill if we appear to be on a login page
        if not is_login_url(page.url):
            return False

    interacted = False
    try:
        # Step 1: email / phone
        if email:
            for sel in (
                "input.cosmos-input",
                "input[name='fm-login-id']",
                "#fm-login-id",
                "input[type='email']",
                "input[placeholder*='email' i]",
                "input[placeholder*='phone' i]",
                "input[placeholder*='Email' i]",
            ):
                try:
                    loc = page.locator(sel).first
                    if loc.count() and loc.is_visible(timeout=800):
                        loc.click(timeout=2000)
                        loc.fill("")
                        # type slowly — less botty than instant fill
                        loc.type(email, delay=40)
                        interacted = True
                        log("Filled email/phone field.")
                        human_delay(0.6, 1.2)
                        break
                except Exception:
                    continue

            if interacted:
                for sel in (
                    "button.cosmos-btn-primary",
                    "button:has-text('Continue')",
                    "button:has-text('Next')",
                    "button[type='submit']",
                ):
                    try:
                        btn = page.locator(sel).first
                        if btn.count() and btn.is_visible(timeout=800):
                            btn.click(timeout=3000)
                            log("Clicked continue after email.")
                            human_delay(1.2, 2.5)
                            break
                    except Exception:
                        continue

        # Step 2: password (may appear after continue)
        if password:
            for _ in range(8):
                found = False
                for sel in (
                    "#fm-login-password",
                    "input[name='fm-login-password']",
                    "input[type='password']",
                ):
                    try:
                        loc = page.locator(sel).first
                        if loc.count() and loc.is_visible(timeout=800):
                            loc.click(timeout=2000)
                            loc.fill("")
                            loc.type(password, delay=35)
                            interacted = True
                            found = True
                            log("Filled password field.")
                            human_delay(0.5, 1.0)
                            break
                    except Exception:
                        continue
                if found:
                    break
                human_delay(0.5, 1.0)

            for sel in (
                "button.cosmos-btn-primary",
                "button:has-text('Sign in')",
                "button:has-text('Sign In')",
                "button:has-text('Log in')",
                "button[type='submit']",
            ):
                try:
                    btn = page.locator(sel).first
                    if btn.count() and btn.is_visible(timeout=800):
                        btn.click(timeout=3000)
                        log("Clicked sign-in. Complete CAPTCHA/2FA if shown.")
                        break
                except Exception:
                    continue
    except Exception as e:
        log(f"Auto-fill stopped: {e}")
    return interacted


def wait_until(
    page,
    *,
    ready: Callable[[], bool],
    description: str,
    timeout_sec: int = 600,
    poll_sec: float = 2.0,
    on_tick: Callable[[int, str], None] | None = None,
) -> bool:
    log(f"Waiting up to {timeout_sec}s: {description}")
    log("  -> Use the opened Chrome window. Finish login / CAPTCHA there.")
    t0 = time.time()
    last_bucket = -1
    while time.time() - t0 < timeout_sec:
        elapsed = int(time.time() - t0)
        try:
            if ready():
                log(f"Ready after {elapsed}s.")
                return True
        except Exception:
            pass
        bucket = elapsed // 15
        if bucket != last_bucket:
            last_bucket = bucket
            url = ""
            try:
                url = page.url or ""
            except Exception:
                pass
            state = "LOGIN" if is_login_url(url) else "LOADING"
            log(f"  [{elapsed:>3}s] {state}  {url[:100]}")
            if on_tick:
                try:
                    on_tick(elapsed, url)
                except Exception:
                    pass
        time.sleep(poll_sec)
    return False


def ensure_on_page(
    page,
    target_url: str,
    *,
    markers: list[str],
    html_markers: list[str] | None = None,
    auto_login: bool = False,
    timeout_sec: int = 600,
    description: str = "target page",
) -> bool:
    """
    Navigate to target_url. If login is required, wait for the user
    (optionally auto-fill). Confirm readiness via body/HTML markers.
    """
    html_markers = html_markers or []

    def page_ready() -> bool:
        url = page.url or ""
        if is_login_url(url):
            return False
        try:
            body = (page.inner_text("body") or "").lower()
        except Exception:
            body = ""
        try:
            html = page.content().lower()
        except Exception:
            html = ""
        # any marker in body or html
        for m in markers:
            if m.lower() in body:
                return True
        for m in html_markers:
            if m.lower() in html:
                return True
        # URL already on target path and not empty shell
        if any(part in url for part in _url_parts(target_url)) and len(body) > 200:
            # still require at least one soft keyword if provided
            if not markers:
                return True
        return False

    def _url_parts(u: str) -> list[str]:
        # e.g. refund-dispute, order/index
        parts = []
        for p in ("/p/", ".html"):
            if p in u:
                pass
        for token in ("refund-dispute", "order/index", "order/detail", "order/list"):
            if token in u:
                parts.append(token)
        return parts or [u]

    log(f"Opening: {target_url}")
    try:
        page.goto(target_url, wait_until="domcontentloaded", timeout=90000)
    except Exception as e:
        log(f"Initial goto warning: {e}")
    human_delay(1.5, 3.0)

    if page_ready():
        log(f"Already on {description} (session cookie worked).")
        return True

    if is_login_url(page.url) or not page_ready():
        log("")
        log("=" * 60)
        log("LOGIN REQUIRED")
        log("  1. In the Chrome window, sign in to AliExpress")
        log("  2. Complete CAPTCHA / 2FA if asked")
        log("  3. Stay until the target page loads")
        log("  (Do not close the window)")
        log("=" * 60)
        log("")

        if auto_login:
            # Go to dedicated login page for cleaner form, then return
            if not is_login_url(page.url):
                try:
                    page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
                    human_delay(1.0, 2.0)
                except Exception:
                    pass
            try_autofill_login(page, force=True)
            human_delay(1.0, 2.0)
            # bounce back to target after fill
            try:
                page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
            except Exception:
                pass

        def on_tick(elapsed: int, url: str) -> None:
            # If user finished login on another page, nudge toward target
            if not is_login_url(url) and not any(
                t in (url or "") for t in _url_parts(target_url)
            ):
                if elapsed > 0 and elapsed % 30 < 3:
                    try:
                        page.goto(
                            target_url, wait_until="domcontentloaded", timeout=30000
                        )
                    except Exception:
                        pass

        ok = wait_until(
            page,
            ready=page_ready,
            description=description,
            timeout_sec=timeout_sec,
            on_tick=on_tick,
        )
        if not ok:
            return False

        # Final navigation to target in case we landed on home
        if not any(t in (page.url or "") for t in _url_parts(target_url)):
            try:
                page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
                human_delay(1.5, 3.0)
            except Exception:
                pass
        return page_ready()

    return True
