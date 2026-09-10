"""Unified desktop launcher.

Two roles, selected automatically:

* **tray** (default for the packaged build): shows a notification-area icon and
  runs the whole app in-process. See ``app.tray``.
* **server**: runs migrations, the background worker and uvicorn in the
  foreground. Used in development (``uv run python run.py``) and by docker.

Force a role with ``--tray`` / ``--server`` or ``QB_ROLE=tray|server``.
"""

import asyncio
import multiprocessing
import os
import sys
import threading
import time
from pathlib import Path

# Ensure ``app`` is importable both in dev and when frozen.
sys.path.insert(0, str(Path(__file__).resolve().parent))


def _open_browser(url: str) -> None:
    """Wait for the server to accept connections, then open the UI."""
    import socket
    from urllib.parse import urlparse

    parsed = urlparse(url)
    host, port = parsed.hostname or "127.0.0.1", parsed.port or 80
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1):
                break
        except OSError:
            time.sleep(0.5)
    else:
        return  # server never came up; skip opening

    # Prefer a native window (system WebView) when pywebview is available,
    # otherwise fall back to the default browser.
    try:
        import webview  # type: ignore

        webview.create_window("Question Bank", url, width=1280, height=800)
        webview.start()
    except Exception:
        import webbrowser

        webbrowser.open(url)




def _check_sqlite_health(db_url: str) -> None:
    """启动时快速校验 SQLite；发现损坏时尝试 WAL checkpoint 恢复并给出明确提示。"""
    if not db_url.startswith("sqlite"):
        return
    import sqlite3

    # sqlite+aiosqlite:////path -> /path
    path = db_url.split(":///", 1)[-1]
    try:
        conn = sqlite3.connect(path)
        try:
            row = conn.execute("PRAGMA quick_check;").fetchone()
            result = (row[0] if row else "").lower()
            if result == "ok":
                return
            print(f"[launcher] sqlite quick_check: {result}", file=sys.stderr)
            # 尝试合并 WAL 并截断，修复常见的主库/WAL 不一致
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            row2 = conn.execute("PRAGMA quick_check;").fetchone()
            print(f"[launcher] sqlite quick_check after checkpoint: {row2}", file=sys.stderr)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        print(f"[launcher] sqlite health check failed: {exc}", file=sys.stderr)

def start_worker() -> None:
    from app.tray import ensure_std_streams

    ensure_std_streams()
    from app import worker

    worker.main()


def run_server() -> None:
    """Run migrations, the worker and uvicorn in THIS process (foreground)."""
    from app.core.config import get_db_url, is_configured, settings
    from app.db.migrations import run_migrations

    settings.DATA_DIR.mkdir(parents=True, exist_ok=True)

    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    open_ui = os.getenv("OPEN_UI", "1") != "0"

    # Apply migrations up front when the database is already configured. On a
    # brand-new install this is skipped; the setup wizard migrates on /complete.
    if is_configured():
        _check_sqlite_health(get_db_url())
        try:
            run_migrations(get_db_url())
        except Exception as exc:  # noqa: BLE001
            print(f"[launcher] migration failed: {exc}", file=sys.stderr)

        # 可选：首次启动自动写入 小学/初中/高中 的学科、标签与知识点。
        # 通过环境变量 AUTO_SEED_SCHOOL_DATA=1 开启（幂等，可重复运行）。
        if os.getenv("AUTO_SEED_SCHOOL_DATA", "0") == "1":
            try:
                from scripts.seed_school_data import main as seed_school_data

                print("[launcher] auto-seeding school data ...", file=sys.stderr)
                asyncio.run(seed_school_data())
                print("[launcher] school data seed complete", file=sys.stderr)
            except Exception as exc:  # noqa: BLE001
                import traceback
                print(f"[launcher] school data seed failed: {exc}", file=sys.stderr)
                traceback.print_exc()

    # Background worker (resilient: it waits internally until configured).
    proc = multiprocessing.Process(target=start_worker, daemon=True)
    proc.start()

    if open_ui:
        threading.Thread(
            target=_open_browser, args=(f"http://{host}:{port}/",), daemon=True
        ).start()

    import uvicorn

    from app.main import app

    uvicorn.run(app, host=host, port=port, log_level=settings.LOG_LEVEL.lower())


def run_tray() -> None:
    from app.tray import run_tray as _run_tray

    _run_tray()


def main() -> None:
    multiprocessing.freeze_support()  # required for frozen Windows builds

    from app.tray import ensure_std_streams

    ensure_std_streams()

    role = os.getenv("QB_ROLE", "").strip().lower()
    if "--server" in sys.argv or role == "server":
        run_server()
    elif "--tray" in sys.argv or role == "tray":
        run_tray()
    elif getattr(sys, "frozen", False):
        run_tray()
    else:
        run_server()


if __name__ == "__main__":
    main()
