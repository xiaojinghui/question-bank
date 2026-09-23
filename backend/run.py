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




def _check_sqlite_health(db_url: str) -> bool:
    """启动时快速校验 SQLite，返回是否可用。

    发现损坏时先尝试 WAL checkpoint 恢复；仍不可用则返回 False，由调用方
    决定是否重建（Hugging Face Space 等无状态部署下直接删库重建最省事）。
    """
    if not db_url.startswith("sqlite"):
        return True
    import sqlite3

    # sqlite+aiosqlite:////path -> /path
    path = db_url.split(":///", 1)[-1]
    try:
        conn = sqlite3.connect(path)
        try:
            row = conn.execute("PRAGMA quick_check;").fetchone()
            result = (row[0] if row else "").lower()
            if result == "ok":
                return True
            print(f"[launcher] sqlite quick_check: {result}", file=sys.stderr)
            # 尝试合并 WAL 并截断，修复常见的主库/WAL 不一致
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            row2 = conn.execute("PRAGMA quick_check;").fetchone()
            print(f"[launcher] sqlite quick_check after checkpoint: {row2}", file=sys.stderr)
            return (row2[0] if row2 else "").lower() == "ok"
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        print(f"[launcher] sqlite health check failed: {exc}", file=sys.stderr)
        return False


def _rebuild_corrupt_sqlite(db_url: str) -> None:
    """删除损坏的 SQLite 文件（含 -wal/-shm），让后续迁移从零重建。

    仅用于无状态/可重建部署（如 Hugging Face Space）；删除前保留一份 .corrupt
    备份以防需要事后诊断。
    """
    if not db_url.startswith("sqlite"):
        return
    import sqlite3

    path = db_url.split(":///", 1)[-1]
    main = Path(path)
    for candidate in (main, Path(f"{path}-wal"), Path(f"{path}-shm")):
        if candidate.exists():
            try:
                if candidate == main:
                    backup = Path(f"{path}.corrupt")
                    candidate.replace(backup)
                    print(f"[launcher] moved corrupt db -> {backup}", file=sys.stderr)
                else:
                    candidate.unlink()
                    print(f"[launcher] removed {candidate.name}", file=sys.stderr)
            except OSError as exc:  # noqa: BLE001
                print(f"[launcher] failed to remove {candidate}: {exc}", file=sys.stderr)

def _ensure_initial_admin() -> None:
    """幂等创建初始管理员账号，并默认开放注册。

    针对「DB_URL 已配置、跳过首次运行向导」的部署（如 Hugging Face Space），
    否则重建后的空库没有任何用户，导致无法登录。账号密码可通过环境变量
    INITIAL_ADMIN_USERNAME / INITIAL_ADMIN_PASSWORD 覆盖，默认 admin/admin123。
    """
    from app.db.session import SessionLocal

    username = os.getenv("INITIAL_ADMIN_USERNAME", "admin").strip() or "admin"
    password = os.getenv("INITIAL_ADMIN_PASSWORD", "admin123")

    from app.crud.crud_user import user as crud_user
    from app.crud.crud_system_setting import system_setting
    from app.schemas.user import UserCreate
    from app.schemas.system_setting import SystemSettingCreate

    async def _run() -> None:
        from app.api.v1.endpoints.login import (
            REGISTRATION_ENABLED_KEY,
        )

        async with SessionLocal() as db:
            existing = await crud_user.get_by_username(db, username=username)
            if existing:
                print(f"[launcher] initial admin '{username}' already exists", file=sys.stderr)
            else:
                await crud_user.create(
                    db,
                    obj_in=UserCreate(
                        username=username,
                        password=password,
                        is_superuser=True,
                        is_active=True,
                    ),
                )
                print(
                    f"[launcher] created initial admin username={username!r} "
                    f"(override via INITIAL_ADMIN_USERNAME / INITIAL_ADMIN_PASSWORD)",
                    file=sys.stderr,
                )

            # 默认开放注册，方便后续自建账号；已存在的设置不覆盖。
            if await system_setting.get_by_key(db, REGISTRATION_ENABLED_KEY) is None:
                await system_setting.create(
                    db,
                    obj_in=SystemSettingCreate(
                        key=REGISTRATION_ENABLED_KEY,
                        value="true",
                        description="Allow self-service registration",
                    ),
                )
                print("[launcher] enabled user registration by default", file=sys.stderr)

    asyncio.run(_run())


def start_worker() -> None:
    from app.tray import ensure_std_streams

    ensure_std_streams()
    try:
        from app import worker

        worker.main()
    except BaseException:
        import traceback

        print("[worker] FATAL startup failure:", file=sys.stderr, flush=True)
        traceback.print_exc(file=sys.stderr)
        # 持久化崩溃堆栈到 /data，供事后诊断（worker 在容器里静默死掉时，
        # HF 日志难以取到，这里落盘一份）。
        try:
            from app.core.config import settings

            crash_path = settings.DATA_DIR / "worker-crash.log"
            with open(crash_path, "a", encoding="utf-8") as f:
                f.write("\n=== worker fatal ===\n")
                traceback.print_exc(file=f)
        except Exception:
            pass
        raise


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
        db_url = get_db_url()
        if not _check_sqlite_health(db_url):
            # 数据库损坏且无法恢复：删除后由迁移从零重建（可重建的无状态部署）。
            _rebuild_corrupt_sqlite(db_url)
        try:
            run_migrations(db_url)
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

        # 确保空库上存在可登录的初始管理员（幂等），并默认开放注册。
        try:
            _ensure_initial_admin()
        except Exception as exc:  # noqa: BLE001
            print(f"[launcher] initial admin setup failed: {exc}", file=sys.stderr)

    # Background worker (resilient: it waits internally until configured).
    # NOTE: run as a daemon *thread* rather than a multiprocessing child.
    # HF Spaces' Docker runtime (gVisor/runsc) has historically been flaky with
    # fork(), and a silently-dead child leaves import tasks stuck in 'pending'
    # with no reachable logs. asyncio.run() creates its own loop in the thread,
    # so the worker is fully self-contained and shares the parent's stdout/stderr
    # (visible in HF logs) instead of forking.
    proc = threading.Thread(target=start_worker, name="qb-worker", daemon=True)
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
