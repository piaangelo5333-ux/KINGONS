import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
SQLITE_PATH = os.getenv("SAB_MM2_DB", "/tmp/hub.db").strip() or "/tmp/hub.db"
IS_POSTGRES = False

try:
    if DATABASE_URL.startswith(("postgres://", "postgresql://")):
        import psycopg
        from psycopg.rows import dict_row

        IS_POSTGRES = True
except Exception:
    IS_POSTGRES = False

_LOCK = threading.Lock()
_SCHEMA_READY = False
_LOGGED_MODE = False


def _log_mode_once() -> None:
    global _LOGGED_MODE
    if _LOGGED_MODE:
        return
    if IS_POSTGRES:
        print("[db] Using PostgreSQL via DATABASE_URL")
    else:
        print(f"[db] Using SQLite at {SQLITE_PATH}")
    _LOGGED_MODE = True


def _sql(query: str) -> str:
    return query.replace("?", "%s") if IS_POSTGRES else query


@contextmanager
def get_conn() -> Iterator[Any]:
    _log_mode_once()
    if IS_POSTGRES:
        conn = psycopg.connect(DATABASE_URL, row_factory=dict_row)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    else:
        parent = os.path.dirname(SQLITE_PATH)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(SQLITE_PATH, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def init_schema(force: bool = False) -> None:
    global _SCHEMA_READY
    with _LOCK:
        if _SCHEMA_READY and not force:
            return

        serial_pk = "SERIAL PRIMARY KEY" if IS_POSTGRES else "INTEGER PRIMARY KEY AUTOINCREMENT"
        statements = [
            """
            CREATE TABLE IF NOT EXISTS giveaways (
                message_id TEXT PRIMARY KEY,
                channel_id TEXT NOT NULL,
                game TEXT NOT NULL DEFAULT 'MIXED',
                prize TEXT NOT NULL,
                winners_count INTEGER NOT NULL DEFAULT 1,
                host_id TEXT NOT NULL,
                ends_at BIGINT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                required_role TEXT,
                entry_cap INTEGER,
                booster_mult INTEGER NOT NULL DEFAULT 2,
                entries_json TEXT NOT NULL DEFAULT '[]',
                winners_json TEXT NOT NULL DEFAULT '[]',
                claimed INTEGER NOT NULL DEFAULT 0,
                updated_at BIGINT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS trades (
                id TEXT PRIMARY KEY,
                message_id TEXT,
                channel_id TEXT,
                user_id TEXT NOT NULL,
                username TEXT NOT NULL,
                trusted INTEGER NOT NULL DEFAULT 0,
                game TEXT NOT NULL,
                offering TEXT NOT NULL,
                wanting TEXT NOT NULL,
                private_server_link TEXT,
                status TEXT NOT NULL DEFAULT 'active',
                last_bump BIGINT NOT NULL DEFAULT 0,
                created_at BIGINT NOT NULL,
                expires_at BIGINT NOT NULL
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS vouches (
                id {serial_pk},
                target_user_id TEXT NOT NULL,
                voucher_user_id TEXT NOT NULL,
                item TEXT NOT NULL,
                proof_url TEXT,
                status TEXT NOT NULL DEFAULT 'valid',
                created_at BIGINT NOT NULL
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS reports (
                id {serial_pk},
                reporter_id TEXT NOT NULL,
                target_id TEXT NOT NULL,
                reason TEXT NOT NULL,
                proof_url TEXT,
                status TEXT NOT NULL DEFAULT 'open',
                created_at BIGINT NOT NULL
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS audit_logs (
                id {serial_pk},
                actor_id TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT NOT NULL,
                meta_json TEXT NOT NULL DEFAULT '{{}}',
                created_at BIGINT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS watchlist (
                user_id TEXT PRIMARY KEY,
                reason TEXT NOT NULL,
                added_at BIGINT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS meta (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL
            )
            """,
        ]
        with get_conn() as conn:
            for stmt in statements:
                conn.execute(stmt)
        _SCHEMA_READY = True


def fetch_all(query: str, params: tuple = ()) -> List[Dict[str, Any]]:
    init_schema()
    with get_conn() as conn:
        cur = conn.execute(_sql(query), params)
        return [dict(r) for r in cur.fetchall()]


def fetch_one(query: str, params: tuple = ()) -> Optional[Dict[str, Any]]:
    init_schema()
    with get_conn() as conn:
        cur = conn.execute(_sql(query), params)
        row = cur.fetchone()
        return dict(row) if row else None


def execute(query: str, params: tuple = ()) -> None:
    init_schema()
    with get_conn() as conn:
        conn.execute(_sql(query), params)
