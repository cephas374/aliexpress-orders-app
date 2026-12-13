# AliExpress Orders

A self-hosted web app for reviewing your AliExpress order history. It collects orders, refunds, item pictures, and package tracking into a local database and presents them in a browser interface with grouping, tagging, charts, and search.

## Overview

AliExpress Orders runs entirely on your own computer. A Python (Flask) backend serves a single-page HTML5 interface, and all data is kept in a local SQLite file. Orders can be collected either with a browser-based scraper (Playwright) or through the optional [aliexpress-mcp](https://github.com/maxwellmezadre/aliexpress-mcp) tool.

**SQLite is the preferred default database.** It is stored locally in the data directory (`./data/aliexpress.sqlite` by default), requires no external database server, and needs no additional setup.

## Key features

- **Browse orders** grouped by item name, order ID, month/year, or category.
- **Refunds** view with refund status and amounts.
- **Packages and tracking**, including a lookup of the last known package location.
- **Item pictures** downloaded from the order pages and shown next to each item.
- **Rename, categorize, tag, and merge** items, including bulk edits.
- **Spend and refund charts** by period.
- **Image search**: find similar items by uploading a photo, using an AI vision model from any OpenAI-compatible server (OpenAI, Ollama, LM Studio, OpenRouter, vLLM, and others).
- **Data audit** tools that check the database for gaps and inconsistencies.

## Prerequisites

- Python 3.10 or newer
- Python packages listed in `requirements.txt` (Flask, Playwright, Beautiful Soup, Pillow, and others)
- Playwright's Chromium browser (only needed for the browser scrapers)
- Optional: [Bun](https://bun.sh) and an [aliexpress-mcp](https://github.com/maxwellmezadre/aliexpress-mcp) checkout, if you want to sync through MCP
- Optional: an AI vision server or API key (for example Ollama or OpenAI), if you want AI image search

## Quick start

```bash
# 1. Get the code
git clone https://github.com/cephas374/aliexpress-orders-app.git
cd aliexpress-orders-app

# 2. Install dependencies
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium

# 3. Initial setup (folders, optional credentials, port)
python configure.py

# 4. Collect your orders (pick one)
python sync_mcp.py --daily       # via aliexpress-mcp (optional)
python scrape_orders.py          # or via the browser scraper
python scrape_refunds.py         # refunds via the browser scraper

# 5. Start the web app
python app.py
```

Then open **http://127.0.0.1:5055** in your browser.

On Windows you can also use the helper scripts `start.bat`, `scrape_orders.bat`, `scrape_refunds.bat`, and `enrich_order_images.bat`. `start.bat` runs `configure.py` automatically if no `.env` file exists yet.

### Initial setup

`python configure.py` asks for:

| Prompt | Default | Notes |
| --- | --- | --- |
| Data directory | `./data` | Holds the SQLite database and caches |
| Images directory | `./data/images` | Order pictures |
| Import directory | `./imports` | Optional, only for importing old CSV/JSON exports |
| aliexpress-mcp folder | not set | Optional, only for MCP syncing |
| AliExpress email / password | not set | Optional; input is hidden. Manual browser login works without saving them |
| AI image search: base URL, model, API key | not set | Optional. Any OpenAI-compatible server, e.g. Ollama `http://localhost:11434/v1` or OpenAI `https://api.openai.com/v1`. The API key is hidden and can be left blank for local servers |
| Host and port | `0.0.0.0` / `5055` | Use `127.0.0.1` to restrict access to this computer |

The answers are saved to `.env`, and the folders are created automatically. Running `configure.py` again shows your current values as defaults and asks before overwriting. Use `python configure.py --defaults` to accept all defaults without prompts.

If the app starts without a `.env` file, it creates the default local folders and prints a reminder to run `python configure.py`.

## Collecting data

| Command | Purpose |
| --- | --- |
| `python scrape_orders.py` | Scrape recent orders in a browser (default: last 30 days). Add `--all` for the full history or `--days N`. |
| `python scrape_refunds.py` | Scrape refunds in a browser. Add `--auto-login` to fill in saved login details; CAPTCHA is always completed manually. |
| `python enrich_order_images.py` | Download item pictures from order detail pages. |
| `python sync_mcp.py --daily` | Sync the past month of orders and refunds, then tracking, through aliexpress-mcp. |
| `python sync_mcp.py --all` | Sync the full order history through aliexpress-mcp. |
| `python build_image_index.py` | Build the picture index used for image search. |

The scrapers open a browser window. Log in to AliExpress there when asked; the saved browser profile is reused on later runs.

## Configuration reference

Settings are read from environment variables and from the `.env` file in the app folder. See `.env.example` for a documented template. Relative paths are resolved from the app folder.

| Variable | Default | Description |
| --- | --- | --- |
| `ALIEXPRESS_DATA_DIR` | `./data` | Data directory (SQLite database, caches) |
| `ALIEXPRESS_DB` | `<data dir>/aliexpress.sqlite` | SQLite database file |
| `ALIEXPRESS_MEDIA_ROOT` | `<data dir>` | Root folder served under `/media` |
| `ALIEXPRESS_IMAGES_DIR` | `<media root>/images` | Order pictures (stored in `orders/<order_id>/`) |
| `ALIEXPRESS_ARCHIVE_IMAGES_DIR` | `./archive/images` | Optional older pictures included in the image index |
| `ALIEXPRESS_IMPORT_ROOT` | `./imports` | Optional old exports for `build_sqlite.py --from-csv` |
| `ALIEXPRESS_EMAIL` | empty | Optional AliExpress login for auto-fill |
| `ALIEXPRESS_PASSWORD` | empty | Optional AliExpress password for auto-fill |
| `ALIEXPRESS_MCP_DIR` | `./aliexpress-mcp` | Optional aliexpress-mcp checkout |
| `ALIEXPRESS_BUN` | `bun` on `PATH` | Bun executable used to run aliexpress-mcp |
| `ALIEXPRESS_MCP_CACHE` | `~/.config/aliexpress-mcp/cache.db` | aliexpress-mcp cache database |
| `REFUND_AMOUNT_OUT` | `<data dir>/mcp-export/refund-amounts.jsonl` | Output of the refund-amount fetch script |
| `ALIEXPRESS_AI_BASE_URL` | `https://api.openai.com/v1` when only a key is set | Base URL of an OpenAI-compatible AI server (`OPENAI_BASE_URL` is also accepted). `/v1` is added if missing |
| `ALIEXPRESS_AI_MODEL` | `gpt-4o-mini` for OpenAI, `llama3.2-vision` otherwise | Vision model used for AI image search |
| `ALIEXPRESS_AI_API_KEY` | empty | API key (`OPENAI_API_KEY` is also accepted). Optional for local servers such as Ollama; sent only when set |
| `ALIEXPRESS_CHATGPT_AUTH_FILE` | empty | Legacy optional JSON auth file holding a ChatGPT access token |
| `ALIEXPRESS_SCRAPE_DELAY_MIN` / `_MAX` | `2.5` / `7.0` | Randomized delay between item actions (seconds) |
| `ALIEXPRESS_SCRAPE_PAGE_DELAY_MIN` / `_MAX` | `4.0` / `12.0` | Randomized delay between pages (seconds) |
| `ALIEXPRESS_HOST` | `0.0.0.0` | Address the web server listens on |
| `ALIEXPRESS_PORT` | `5055` | Port of the web server |

### AI image search

AI image search is optional and works with any server that offers an OpenAI-compatible chat API with image input. Configure it with `python configure.py` or in `.env`.

Ollama on the same computer (no API key needed):

```bash
ALIEXPRESS_AI_BASE_URL=http://localhost:11434/v1
ALIEXPRESS_AI_MODEL=llama3.2-vision
```

OpenAI:

```bash
ALIEXPRESS_AI_BASE_URL=https://api.openai.com/v1
ALIEXPRESS_AI_MODEL=gpt-4o-mini
ALIEXPRESS_AI_API_KEY=your-api-key-here
```

LM Studio, OpenRouter, vLLM, and similar servers work the same way: set their base URL, the vision model name, and an API key only if the server requires one. If AI image search is not configured, the photo search returns a message asking you to run `python configure.py`.

### Folders created at runtime

| Folder | Contents |
| --- | --- |
| `data/` | SQLite database, scrape cache, logs |
| `data/images/orders/<order_id>/` | Downloaded item pictures |
| `imports/` | Optional old exports |

All of these are excluded from version control.

## Project structure

```
aliexpress-orders-app/
├── app.py                    Flask web server and JSON API
├── configure.py              Interactive first-time setup (writes .env)
├── config.py                 Loads .env and resolves folders and settings
├── db.py                     SQLite schema and connection helpers
├── static/index.html         Web interface
├── scrape_orders.py          Browser scraper for orders
├── scrape_refunds.py         Browser scraper for refunds
├── browser_session.py        Shared Playwright browser/login helpers
├── scrape_helpers.py         Scraping utilities and credential lookup
├── sync_mcp.py               Sync via the optional aliexpress-mcp tool
├── fetch_refund_amounts.ts   Refund amount lookup through aliexpress-mcp (Bun)
├── order_images.py           Item picture extraction
├── enrich_order_images.py    Download pictures from order detail pages
├── fix_images_from_raw.py    Repair picture links from saved pages
├── build_image_index.py      Picture index for image search
├── image_index.py            Picture index lookups
├── image_search.py           Image similarity search
├── chatgpt_photo.py          Optional AI image search (any OpenAI-compatible server)
├── item_identity.py          Rules for grouping identical items
├── actions.py                Background actions triggered from the web UI
├── audit_data.py             Data audit and verification report
├── build_sqlite.py           Create the database or import old exports
├── reset_db.py               Reset the database (asks for confirmation)
├── requirements.txt          Python dependencies
├── .env.example              Configuration template
└── *.bat                     Windows helper scripts
```

## Data audit and maintenance

- **Audit the database:** `python audit_data.py` checks for missing fields, orphaned rows, and other inconsistencies and writes a verification report. Add `--sample 15` to control sample sizes.
- **Reset the database:** `python reset_db.py` recreates an empty database after confirmation. Pictures are kept unless you pass `--also-images`.
- **Rebuild or import:** `python build_sqlite.py` creates the schema; `--from-csv` imports old exports from the import directory.
- **Backups:** copy the SQLite file in the data directory and the images directory.

## Security

- Credentials (AliExpress login, API keys) stay on your computer in `.env`, which is excluded from version control by `.gitignore`.
- Never commit `.env`, browser profiles, session files, or the database. The database and downloaded pages contain your personal order history.
- Login details are optional. You can always log in manually in the browser window instead.
- By default the web server listens on all network interfaces (`0.0.0.0`) and has no login of its own. Set `ALIEXPRESS_HOST=127.0.0.1` if only this computer should have access, and do not expose the port to the internet.
- `open_firewall_5055.bat` opens port 5055 in Windows Firewall for access from other devices on your local network. Run it only if you need that.

## Credits / Acknowledgments

- [maxwellmezadre/aliexpress-mcp](https://github.com/maxwellmezadre/aliexpress-mcp) - used for syncing AliExpress orders, refunds, and tracking via `sync_mcp.py` and `fetch_refund_amounts.ts`.
