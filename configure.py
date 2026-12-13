#!/usr/bin/env python3
"""Interactive first-time setup for the AliExpress Orders app.

Asks for folders, optional credentials, and the web port, then writes a local
`.env` file (git-ignored). Uses only the Python standard library.

    python configure.py            # interactive
    python configure.py --defaults # accept every default without prompting

Existing values in .env are shown as the defaults, and nothing is written until
you confirm at the end. Keys in .env that this script does not manage are kept.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
ENV_FILE = APP_DIR / ".env"

MANAGED = [
    "ALIEXPRESS_DATA_DIR",
    "ALIEXPRESS_IMAGES_DIR",
    "ALIEXPRESS_IMPORT_ROOT",
    "ALIEXPRESS_MCP_DIR",
    "ALIEXPRESS_EMAIL",
    "ALIEXPRESS_PASSWORD",
    "ALIEXPRESS_AI_BASE_URL",
    "ALIEXPRESS_AI_MODEL",
    "ALIEXPRESS_AI_API_KEY",
    "ALIEXPRESS_HOST",
    "ALIEXPRESS_PORT",
]


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def ask(prompt: str, default: str = "", *, use_defaults: bool = False) -> str:
    if use_defaults:
        return default
    suffix = f" [{default}]" if default else ""
    try:
        answer = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        return default
    return answer or default


def ask_secret(prompt: str, current: str, *, use_defaults: bool = False) -> str:
    """Ask for a secret without echoing it. Enter keeps the current value."""
    if use_defaults:
        return current
    hint = " (saved; press Enter to keep)" if current else " (press Enter to skip)"
    try:
        answer = getpass.getpass(f"{prompt}{hint}: ").strip()
    except (EOFError, KeyboardInterrupt):
        return current
    return answer or current


def ask_yes_no(prompt: str, default: bool = False, *, use_defaults: bool = False) -> bool:
    if use_defaults:
        return default
    suffix = " [Y/n]" if default else " [y/N]"
    try:
        answer = input(f"{prompt}{suffix}: ").strip().lower()
    except EOFError:
        return default
    if not answer:
        return default
    return answer in ("y", "yes")


def quote(value: str) -> str:
    if value and (value != value.strip() or any(c in value for c in ' #"\'')):
        return '"' + value.replace('"', '\\"') + '"'
    return value


def make_dir(raw: str) -> Path | None:
    if not raw:
        return None
    path = Path(os.path.expandvars(raw)).expanduser()
    if not path.is_absolute():
        path = APP_DIR / path
    try:
        path.mkdir(parents=True, exist_ok=True)
        return path
    except OSError as exc:
        print(f"  Warning: could not create {path}: {exc}")
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Configure the AliExpress Orders app.")
    parser.add_argument("--defaults", action="store_true", help="accept defaults without prompting")
    args = parser.parse_args(argv)
    d = args.defaults
    existing = read_env(ENV_FILE)

    print("AliExpress Orders - initial setup")
    print("Press Enter to accept the value in brackets. Paths may be relative to this folder.\n")

    print("1) Folders")
    data_dir = ask("Data directory (SQLite database, caches)", existing.get("ALIEXPRESS_DATA_DIR", "./data"), use_defaults=d)
    images_dir = ask("Images directory", existing.get("ALIEXPRESS_IMAGES_DIR", "./data/images"), use_defaults=d)
    import_root = ask(
        "Import directory for old CSV/JSON exports (optional)",
        existing.get("ALIEXPRESS_IMPORT_ROOT", "./imports"),
        use_defaults=d,
    )

    print("\n2) Optional: aliexpress-mcp sync (orders, refunds, tracking)")
    mcp_dir = existing.get("ALIEXPRESS_MCP_DIR", "")
    if not d and ask_yes_no("Configure the aliexpress-mcp folder?", bool(mcp_dir)):
        mcp_dir = ask("Path to your aliexpress-mcp checkout (blank to skip)", mcp_dir)

    print("\n3) Optional: AliExpress login for automatic form filling")
    print("   Manual login in the browser always works; nothing needs to be saved.")
    email = existing.get("ALIEXPRESS_EMAIL", "")
    password = existing.get("ALIEXPRESS_PASSWORD", "")
    if not d:
        if ask_yes_no("Save AliExpress login details for auto-fill?", bool(email or password)):
            email = ask("AliExpress email", email)
            password = ask_secret("AliExpress password", password)
        elif email or password:
            if ask_yes_no("Remove the saved AliExpress login from .env?", False):
                email = password = ""

    print("\n4) Optional: AI image search (any OpenAI-compatible server)")
    print("   Examples: Ollama http://localhost:11434/v1, LM Studio http://localhost:1234/v1,")
    print("   OpenAI https://api.openai.com/v1. Leave everything blank to disable.")
    ai_base = existing.get("ALIEXPRESS_AI_BASE_URL", "") or existing.get("OPENAI_BASE_URL", "")
    ai_model = existing.get("ALIEXPRESS_AI_MODEL", "")
    ai_key = existing.get("ALIEXPRESS_AI_API_KEY", "") or existing.get("OPENAI_API_KEY", "")
    if not d and ask_yes_no("Configure AI image search?", bool(ai_base or ai_key)):
        ai_base = ask(
            "AI server base URL (blank = OpenAI if an API key is given)",
            ai_base,
        )
        if not ai_model:
            if not ai_base or "api.openai.com" in ai_base:
                ai_model = "gpt-4o-mini"
            else:
                ai_model = "llama3.2-vision"
        ai_model = ask("Vision model name", ai_model)
        ai_key = ask_secret("API key (blank for local servers such as Ollama)", ai_key)
    elif not d and (ai_base or ai_key):
        if ask_yes_no("Disable AI image search and remove its settings from .env?", False):
            ai_base = ai_model = ai_key = ""

    print("\n5) Web server")
    host = ask("Host to listen on (127.0.0.1 = this computer only)", existing.get("ALIEXPRESS_HOST", "0.0.0.0"), use_defaults=d)
    while True:
        port = ask("Port", existing.get("ALIEXPRESS_PORT", "5055"), use_defaults=d)
        if port.isdigit() and 1 <= int(port) <= 65535:
            break
        print("  Please enter a port between 1 and 65535.")

    new = {
        "ALIEXPRESS_DATA_DIR": data_dir,
        "ALIEXPRESS_IMAGES_DIR": images_dir,
        "ALIEXPRESS_IMPORT_ROOT": import_root,
        "ALIEXPRESS_MCP_DIR": mcp_dir,
        "ALIEXPRESS_EMAIL": email,
        "ALIEXPRESS_PASSWORD": password,
        "ALIEXPRESS_AI_BASE_URL": ai_base,
        "ALIEXPRESS_AI_MODEL": ai_model,
        "ALIEXPRESS_AI_API_KEY": ai_key,
        "ALIEXPRESS_HOST": host,
        "ALIEXPRESS_PORT": port,
    }

    print("\nSummary (secrets are hidden):")
    for key in MANAGED:
        value = new[key]
        if key in ("ALIEXPRESS_PASSWORD", "ALIEXPRESS_AI_API_KEY"):
            value = "(set)" if value else "(not set)"
        print(f"  {key}={value or '(not set)'}")

    if not d:
        question = (
            f"\n{ENV_FILE.name} already exists. Save these settings?"
            if ENV_FILE.is_file()
            else "\nSave these settings to .env?"
        )
        if not ask_yes_no(question, True):
            print("No changes written.")
            return 0

    lines = ["# Local settings written by configure.py. Do not commit this file.", ""]
    for key in MANAGED:
        if new[key] or key in ("ALIEXPRESS_DATA_DIR", "ALIEXPRESS_PORT"):
            lines.append(f"{key}={quote(new[key])}")
    legacy = {"OPENAI_API_KEY", "OPENAI_BASE_URL"} if (ai_key or ai_base) else set()
    kept = {k: v for k, v in existing.items() if k not in MANAGED and k not in legacy}
    if kept:
        lines += ["", "# Other settings kept from the previous .env"]
        lines += [f"{k}={quote(v)}" for k, v in kept.items()]
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(ENV_FILE, 0o600)
    except OSError:
        pass

    print(f"\nSaved {ENV_FILE}")
    for label, raw in (("data", data_dir), ("images", images_dir), ("imports", import_root)):
        created = make_dir(raw)
        if created:
            print(f"  {label}: {created}")
    print("\nNext steps:")
    print("  python sync_mcp.py        # optional MCP sync")
    print("  python scrape_orders.py   # or scrape with a browser")
    print("  python app.py             # start the web app")
    return 0


if __name__ == "__main__":
    sys.exit(main())
