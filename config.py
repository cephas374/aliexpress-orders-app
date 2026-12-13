"""Paths and runtime settings for the AliExpress review app."""
from __future__ import annotations

import os
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent

# Load Aliexpress/.env into process env (does not override existing OS vars)
_ENV_FILE = APP_DIR / ".env"
try:
    from dotenv import load_dotenv

    if _ENV_FILE.is_file():
        load_dotenv(_ENV_FILE, override=False)
except ImportError:
    # Fallback: simple KEY=VALUE parser if python-dotenv is not installed
    if _ENV_FILE.is_file():
        for _line in _ENV_FILE.read_text(encoding="utf-8").splitlines():
            _line = _line.strip()
            if not _line or _line.startswith("#") or "=" not in _line:
                continue
            _k, _v = _line.split("=", 1)
            _k = _k.strip()
            _v = _v.strip().strip('"').strip("'")
            if _k and _k not in os.environ:
                os.environ[_k] = _v

ENV_FILE = _ENV_FILE


def resolve_path(value: str | os.PathLike, default: Path) -> Path:
    """Resolve a configured path. Relative paths are relative to the app folder."""
    raw = str(value).strip() if value is not None else ""
    if not raw:
        return default.resolve()
    path = Path(os.path.expandvars(raw)).expanduser()
    if not path.is_absolute():
        path = APP_DIR / path
    return path.resolve()


def _env_path(name: str, default: Path) -> Path:
    return resolve_path(os.environ.get(name, ""), default)


# SQLite is the default (and only required) database. It is a local file; no
# external database server is needed.
DATA_DIR = _env_path("ALIEXPRESS_DATA_DIR", APP_DIR / "data")
DB_PATH = _env_path("ALIEXPRESS_DB", DATA_DIR / "aliexpress.sqlite")
STATIC_DIR = APP_DIR / "static"

# Pictures / media (not committed to the repo). Defaults live under data/.
# Layout:
#   data/images/orders/<order_id>/item_01.jpg
#   data/images/by_key/<image_key_hash>.jpg   (optional dedupe path)
MEDIA_ROOT = _env_path("ALIEXPRESS_MEDIA_ROOT", DATA_DIR)
IMAGES_DIR = _env_path("ALIEXPRESS_IMAGES_DIR", MEDIA_ROOT / "images")
ORDER_IMAGES_DIR = IMAGES_DIR / "orders"

# Optional source of exported CSVs / legacy DB.
# Only used if you explicitly run: build_sqlite.py --from-csv
IMPORT_ROOT = _env_path("ALIEXPRESS_IMPORT_ROOT", APP_DIR / "imports")

# Scraping credentials — never hardcode secrets in source
ALIEXPRESS_EMAIL = os.environ.get("ALIEXPRESS_EMAIL", "").strip()
ALIEXPRESS_PASSWORD = os.environ.get("ALIEXPRESS_PASSWORD", "").strip()

# Human-like delays (seconds) to reduce bot detection risk
SCRAPE_DELAY_MIN = float(os.environ.get("ALIEXPRESS_SCRAPE_DELAY_MIN", "2.5"))
SCRAPE_DELAY_MAX = float(os.environ.get("ALIEXPRESS_SCRAPE_DELAY_MAX", "7.0"))
SCRAPE_PAGE_DELAY_MIN = float(os.environ.get("ALIEXPRESS_SCRAPE_PAGE_DELAY_MIN", "4.0"))
SCRAPE_PAGE_DELAY_MAX = float(os.environ.get("ALIEXPRESS_SCRAPE_PAGE_DELAY_MAX", "12.0"))

HOST = os.environ.get("ALIEXPRESS_HOST", "0.0.0.0")
PORT = int(os.environ.get("ALIEXPRESS_PORT", "5055"))


def ensure_data_dir() -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DATA_DIR


def is_configured() -> bool:
    """True once the initial setup (configure.py) has written a .env file."""
    return ENV_FILE.is_file()


def ensure_media_dirs() -> Path:
    """Create the picture folders."""
    MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    ORDER_IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    return MEDIA_ROOT
