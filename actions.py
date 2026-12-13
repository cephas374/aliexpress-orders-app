"""Background scrape / refresh jobs launched from the web UI."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from config import APP_DIR, DATA_DIR, ensure_data_dir

STATUS_PATH = DATA_DIR / "action_status.json"
_lock = threading.RLock()  # re-entrant: start_job may call get_status while holding lock
_proc: subprocess.Popen | None = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write(status: dict) -> None:
    ensure_data_dir()
    STATUS_PATH.write_text(json.dumps(status, indent=2), encoding="utf-8")


def _read_status_file() -> dict:
    if not STATUS_PATH.exists():
        return {"running": False, "action": None, "message": "idle", "ok": True}
    try:
        data = json.loads(STATUS_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"running": False, "action": None, "message": "status invalid", "ok": False}
        return data
    except Exception:
        return {"running": False, "action": None, "message": "status unreadable", "ok": False}


def _reconcile_process(data: dict) -> dict:
    """Update status from live process handle. Caller must hold _lock."""
    global _proc
    if data.get("running") and _proc is not None and _proc.poll() is not None:
        code = _proc.returncode
        data["running"] = False
        data["exit_code"] = code
        data["finished_at"] = _now()
        data["ok"] = code == 0
        data["message"] = (
            f"Finished OK" if code == 0 else f"Failed (exit {code})"
        )
        _write(data)
        _proc = None
    elif data.get("running") and _proc is None:
        # Process handle lost after app restart — do not leave UI stuck "running"
        data["running"] = False
        data["ok"] = False
        data["message"] = data.get("message") or (
            "Sync interrupted (app restarted). Click the button again if needed."
        )
        if data.get("exit_code") is None:
            data["exit_code"] = -1
        _write(data)
    return data


def get_status() -> dict:
    with _lock:
        data = _read_status_file()
        return _reconcile_process(data)


def is_busy() -> bool:
    return bool(get_status().get("running"))


def start_job(action: str, args: list[str], message: str) -> dict:
    """Start a python script under Aliexpress/ as a background job."""
    global _proc
    with _lock:
        st = _reconcile_process(_read_status_file())
        if st.get("running"):
            return {
                "ok": False,
                "error": f"Already running: {st.get('action')} — wait for it to finish.",
                "status": st,
            }
        ensure_data_dir()
        log_path = DATA_DIR / "action_last.log"
        py = sys.executable
        script = APP_DIR / args[0]
        if not script.is_file():
            return {
                "ok": False,
                "error": f"Script not found: {script}",
                "status": get_status(),
            }
        cmd = [py, str(script), *args[1:]]
        # open log
        try:
            log_f = open(log_path, "w", encoding="utf-8", errors="replace")
        except Exception as e:
            return {"ok": False, "error": f"Cannot open log: {e}"}

        log_f.write(f"$ {' '.join(cmd)}\n")
        log_f.write(f"started_at {_now()}\n\n")
        log_f.flush()
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        # Avoid Windows cp1252 UnicodeEncodeError on log lines
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        try:
            _proc = subprocess.Popen(
                cmd,
                cwd=str(APP_DIR),
                stdout=log_f,
                stderr=subprocess.STDOUT,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
        except Exception as e:
            try:
                log_f.write(f"\nFAILED TO START: {e}\n")
                log_f.close()
            except Exception:
                pass
            return {"ok": False, "error": f"Failed to start: {e}"}

        status = {
            "ok": True,
            "running": True,
            "action": action,
            "pid": _proc.pid,
            "cmd": cmd,
            "message": message,
            "started_at": _now(),
            "finished_at": None,
            "exit_code": None,
            "log_path": str(log_path),
        }
        _write(status)

        def _watch(p: subprocess.Popen, lf, started_at: str, act: str, c: list[str]):
            global _proc
            try:
                p.wait()
            except Exception:
                pass
            code = p.returncode
            try:
                lf.write(f"\n\n[exit {code}]\n")
                lf.flush()
                lf.close()
            except Exception:
                pass
            with _lock:
                cur = {
                    "ok": code == 0,
                    "running": False,
                    "action": act,
                    "pid": p.pid,
                    "cmd": c,
                    "message": (
                        "Finished OK" if code == 0 else f"Failed (exit {code})"
                    ),
                    "started_at": started_at,
                    "finished_at": _now(),
                    "exit_code": code,
                    "log_path": str(log_path),
                }
                _write(cur)
                if _proc is p:
                    _proc = None

        threading.Thread(
            target=_watch,
            args=(_proc, log_f, status["started_at"], action, cmd),
            daemon=True,
        ).start()
        return {"ok": True, "status": status}


def read_log_tail(n: int = 40) -> str:
    path = DATA_DIR / "action_last.log"
    if not path.exists():
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-n:])
    except Exception as e:
        return str(e)
