# AliExpress Orders App (HTML5 + SQLite)

New app under `Aliexpress/` (legacy tools live in `OLD/`).

## Features

- **SQLite** database in `data/aliexpress.sqlite`
- **HTML5 UI** tabs:
  - **By Item Name** — group by display name (or title); rename per line item
  - **By Order ID** — orders with nested items & refunds
  - **By Month / Year** — spend / refund charts + drill into a period
  - **By Category** — auto or manual categories; bulk re-tag
  - **Refunds** / **All Items**
- Credentials for scraping via **environment variables only** (see `.env.example`)
- Scrape helpers use **randomized delays** to reduce bot detection risk

## Item identity rules

- **Name** comes from the **order page** (`order_title`), not product-page OG tags.
- **By Item** groups by **name + order image** (`group_key`).  
  Same title with a different order-page image = **separate items**.
- Optional **display_name** rename is still supported and used when set.

## Fresh scrape (you run it)

Do **not** import Downloads/CSV history. Pictures go to:

`F:\PROJECT STUFF\ALIEXPRESS\images\orders\<order_id>\`

### Wipe once only

```bat
cd Aliexpress
py -3.12 reset_db.py
```

(Confirm with `YES`. Does **not** wipe pictures unless you add `--also-images`.)

### Every other run — append / resume (keeps DB)

```bat
cd Aliexpress
py -3.12 -m pip install -r requirements.txt
py -3.12 -m playwright install chromium

py -3.12 scrape_orders.py
REM or double-click:
scrape_orders.bat
```

### Refunds scrape

**Manual login by default** (most reliable with CAPTCHA). Reuses the shared
browser profile (or your existing orders profile) so you only log in once.

```bat
py -3.12 scrape_refunds.py
REM or:
scrape_refunds.bat

REM optional: auto-fill .env email/password, still do CAPTCHA yourself
py -3.12 scrape_refunds.py --auto-login
```

### Pictures (correct source)

**Canonical image** for each line item is on the **order detail** page:

`.order-detail-item-content-img`

```bat
REM After orders are scraped, enrich images from each order detail page:
py -3.12 enrich_order_images.py --max-orders 20
REM or all pending:
enrich_order_images.bat

REM single order:
py -3.12 enrich_order_images.py --order-id 8212805324454408
```

Saves under `F:\PROJECT STUFF\ALIEXPRESS\images\orders\<order_id>\`.  
Then restart `start.bat`.

Optional credentials (auto-fill only; CAPTCHA still manual):

```bat
set ALIEXPRESS_EMAIL=you@example.com
set ALIEXPRESS_PASSWORD=...
```

Slow pacing (seconds):

```bat
set ALIEXPRESS_SCRAPE_DELAY_MIN=3
set ALIEXPRESS_SCRAPE_DELAY_MAX=8
set ALIEXPRESS_SCRAPE_PAGE_DELAY_MIN=5
set ALIEXPRESS_SCRAPE_PAGE_DELAY_MAX=15
```

Test on a few pages first:

```bat
py -3.12 scrape_orders.py --max-pages 2
```

Then open the UI:

```bat
py -3.12 app.py
```

Raw page HTML is saved under `data/scrape_raw/` for debugging.

**Optional** re-import of old exports (usually not wanted):

```bat
py -3.12 build_sqlite.py --from-csv
```

## Quick start

```bat
cd Aliexpress
py -3.12 -m pip install -r requirements.txt
py -3.12 scrape_orders.py
py -3.12 app.py
```

Wipe DB only when you intentionally want a clean start (`reset_db.py`).

Or double-click `start.bat`.

Open: **http://127.0.0.1:5055** (listens on **0.0.0.0:5055**)

### Build options

| Command | Effect |
|---------|--------|
| `py -3.12 build_sqlite.py` | Migrate from Downloads legacy DB if present, else CSV |
| `py -3.12 build_sqlite.py --from-db PATH` | Copy/migrate a specific `.sqlite` |
| `py -3.12 build_sqlite.py --from-csv --force` | Rebuild from CSV exports |
| `py -3.12 build_sqlite.py --empty --force` | Empty schema only |

Default import root:

`C:\path\to\aliexpress_orders_merged`

Override with `ALIEXPRESS_IMPORT_ROOT`.

## Renaming items

On any item card (or order modal):

1. Edit **Display name**
2. Click **Save**

Grouping **By Item Name** uses:

`display_name` if set, otherwise original `title`.

Bulk rename: select items → sidebar **Bulk rename**.

## Categories

- Change the category dropdown on an item (saved as `category_method = manual`)
- Bulk apply from the sidebar
- Add custom categories anytime

## Scraping (credentials + slow pace)

```powershell
$env:ALIEXPRESS_EMAIL = "you@example.com"
$env:ALIEXPRESS_PASSWORD = "..."
# optional pacing
$env:ALIEXPRESS_SCRAPE_DELAY_MIN = "3"
$env:ALIEXPRESS_SCRAPE_DELAY_MAX = "8"
```

Use `scrape_helpers.py` (`human_delay`, `page_delay`, `credentials`) from future scrape scripts.
Legacy scrapers are under `OLD/` — **do not commit passwords**. Prefer env vars.

## Data audit (double-check on AliExpress)

```bat
py -3.12 audit_data.py
py -3.12 audit_data.py --sample 15 --probe --probe-count 10
```

Writes under `data/audits/<timestamp>/`:

| File | Purpose |
|------|---------|
| `AUDIT_REPORT.md` | Integrity findings + manual checklist |
| `verify_samples.csv` | Curated orders with AliExpress URLs — fill `result` / `notes` |
| `verify_samples.json` | Same samples with nested items/refunds |
| `audit_summary.json` | Machine-readable findings |

**How to verify:** log into AliExpress → open links in `verify_samples.csv` → confirm date, status, total, line items, refunds → mark `PASS` / `FAIL` / `PARTIAL`.

HTTP `--probe` only checks public URL reachability (often login redirect). Real verification requires a logged-in browser.

## Layout

```
Aliexpress/
  app.py              # Flask API + static host
  build_sqlite.py     # DB build / migrate
  audit_data.py       # Data integrity + AliExpress verify pack
  config.py           # paths & env
  db.py               # schema
  scrape_helpers.py   # delays + credentials
  static/index.html   # HTML5 UI
  data/               # aliexpress.sqlite + audits/
  OLD/                # previous scripts
  start.bat
```
