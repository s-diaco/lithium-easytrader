"""SQLite execution ledger, multi-tenant user store, idempotent state, and audit logging."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from .auth import hash_password, normalize_username
from .config import OrderInput, OrderSide
from .timeutil import (
    BROKER_CLOCK_STATUS_FRESHNESS_S,
    HIGH_PRECISION_CLOCK_SOURCES,
    BrokerClockSource,
    BrokerClockStatus,
    normalize_symbol_key,
    now_tehran,
    parse_execute_at,
    to_epoch_ms,
)

logger = logging.getLogger(__name__)

OrderStatus = Literal[
    "PENDING",
    "PREWARMING",
    "PREWARMED",
    "SUBMITTING",
    "SUBMITTED",
    "DRY_RUN_DONE",
    "FAILED",
    "UNKNOWN",
    "CANCELLED",
]
UserRole = Literal["admin", "user"]

EDITABLE_STATUSES = {"PENDING", "FAILED", "CANCELLED"}
ACTIVE_SCHEDULE_STATUSES = {"PENDING", "PREWARMING", "PREWARMED"}
LOCKED_STATUSES = {"SUBMITTING", "SUBMITTED", "DRY_RUN_DONE", "UNKNOWN"}
TELEGRAM_CHAT_ID_RE = re.compile(r"^(?:-?\d{3,32}|@[A-Za-z0-9_]{5,32})$")


def normalize_telegram_chat_id(value: str) -> str:
    """Validate and normalize an optional Telegram chat ID or @username."""
    cleaned = value.strip()
    if not cleaned:
        return ""
    if not TELEGRAM_CHAT_ID_RE.match(cleaned):
        raise ValueError(
            "Telegram chat ID must be empty, a numeric ID (e.g. 123456789 or -100...), "
            "or a @channel_name"
        )
    return cleaned


@dataclass(frozen=True, slots=True)
class UserRecord:
    """Persisted multi-tenant user row from SQLite."""

    id: int
    username: str
    password_hash: str
    role: UserRole
    enabled: bool
    kill_switch: bool
    session_status: str
    session_checked_at: str
    session_detail: str
    telegram_chat_id: str
    created_at: str
    updated_at: str
    retry_max_attempts: int = 1
    retry_window_ms: int = 0
    retry_interval_ms: int = 350
    submit_attempts: int = 0

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


@dataclass(frozen=True, slots=True)
class OrderRecord:
    """Persisted order row from SQLite."""

    id: int
    user_id: int
    username: str
    order_key: str
    symbol: str
    side: OrderSide
    quantity: int
    price: int
    max_total_value: int
    execute_at: str
    execute_at_ms: int
    enabled: bool
    dry_run: bool
    status: OrderStatus
    notes: str
    scheduled_trigger_at: str | None
    actual_trigger_at: str | None
    completed_at: str | None
    trigger_drift_ms: float | None
    exec_duration_ms: float | None
    last_error: str | None
    prewarm_screenshot: str | None
    result_screenshot: str | None
    created_at: str
    updated_at: str
    retry_max_attempts: int = 1
    retry_window_ms: int = 0
    retry_interval_ms: int = 350
    submit_attempts: int = 0

    @property
    def execute_at_dt(self) -> datetime:
        return parse_execute_at(self.execute_at)

    @property
    def total_value(self) -> int:
        return self.quantity * self.price


def _escape_like(value: str) -> str:
    """Escape SQLite LIKE wildcards using backslash as the escape character."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True, slots=True)
class AuditLogRecord:
    """Audit event entry stored in SQLite."""

    id: int
    user_id: int | None
    created_at: str
    level: str
    order_key: str | None
    event: str
    details_json: str | None
    username: str | None = None


@dataclass(frozen=True, slots=True)
class ImportSummary:
    """Result of importing orders from YAML."""

    inserted: list[str]
    updated: list[str]
    skipped_locked: list[str]


class Ledger:
    """Thread-safe SQLite ledger enforcing multi-tenant isolation and financial idempotency."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
            (table_name,),
        ).fetchone()
        return row is not None

    @staticmethod
    def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        return {str(r["name"]) for r in rows}

    def _init_schema(self) -> None:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL DEFAULT '',
                    role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('admin', 'user')),
                    enabled INTEGER NOT NULL DEFAULT 1,
                    kill_switch INTEGER NOT NULL DEFAULT 0,
                    session_status TEXT NOT NULL DEFAULT 'unknown',
                    session_checked_at TEXT NOT NULL DEFAULT '',
                    session_detail TEXT NOT NULL DEFAULT 'Not checked yet',
                    session_account TEXT NOT NULL DEFAULT '',
                    telegram_chat_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS app_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

            legacy_user_id: int | None = None
            if self._table_exists(conn, "orders") and "user_id" not in self._table_columns(
                conn, "orders"
            ):
                legacy_user_id = self._ensure_legacy_migration_user(conn, now_iso)
                self._migrate_legacy_orders_table(conn, legacy_user_id)
            else:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS orders (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        order_key TEXT NOT NULL,
                        symbol TEXT NOT NULL,
                        side TEXT NOT NULL CHECK(side IN ('buy', 'sell')),
                        quantity INTEGER NOT NULL CHECK(quantity > 0),
                        price INTEGER NOT NULL CHECK(price > 0),
                        max_total_value INTEGER NOT NULL CHECK(max_total_value > 0),
                        execute_at TEXT NOT NULL,
                        execute_at_ms INTEGER NOT NULL,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        dry_run INTEGER NOT NULL DEFAULT 1,
                        status TEXT NOT NULL DEFAULT 'PENDING',
                        notes TEXT NOT NULL DEFAULT '',
                        scheduled_trigger_at TEXT,
                        actual_trigger_at TEXT,
                        completed_at TEXT,
                        trigger_drift_ms REAL,
                        exec_duration_ms REAL,
                        last_error TEXT,
                        prewarm_screenshot TEXT,
                        result_screenshot TEXT,
                        retry_max_attempts INTEGER NOT NULL DEFAULT 1,
                        retry_window_ms INTEGER NOT NULL DEFAULT 0,
                        retry_interval_ms INTEGER NOT NULL DEFAULT 350,
                        submit_attempts INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        UNIQUE(user_id, order_key)
                    );

                    CREATE INDEX IF NOT EXISTS idx_orders_status_exec
                        ON orders(status, execute_at_ms);

                    CREATE INDEX IF NOT EXISTS idx_orders_user_exec
                        ON orders(user_id, execute_at_ms, id);
                    """
                )

            order_cols = self._table_columns(conn, "orders")
            for col_name, col_def in (
                ("retry_max_attempts", "INTEGER NOT NULL DEFAULT 1"),
                ("retry_window_ms", "INTEGER NOT NULL DEFAULT 0"),
                ("retry_interval_ms", "INTEGER NOT NULL DEFAULT 350"),
                ("submit_attempts", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col_name not in order_cols:
                    conn.execute(f"ALTER TABLE orders ADD COLUMN {col_name} {col_def}")

            if self._table_exists(conn, "audit_logs"):
                if "user_id" not in self._table_columns(conn, "audit_logs"):
                    conn.execute(
                        "ALTER TABLE audit_logs ADD COLUMN user_id INTEGER "
                        "REFERENCES users(id) ON DELETE SET NULL"
                    )
                    if legacy_user_id is None:
                        row = conn.execute(
                            "SELECT id FROM users ORDER BY id ASC LIMIT 1"
                        ).fetchone()
                        legacy_user_id = int(row["id"]) if row else None
                    if legacy_user_id is not None:
                        conn.execute(
                            "UPDATE audit_logs SET user_id = ? WHERE user_id IS NULL",
                            (legacy_user_id,),
                        )
            else:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS audit_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                        created_at TEXT NOT NULL,
                        level TEXT NOT NULL,
                        order_key TEXT,
                        event TEXT NOT NULL,
                        details_json TEXT
                    );
                    """
                )

            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_audit_logs_created
                    ON audit_logs(id DESC);

                CREATE INDEX IF NOT EXISTS idx_audit_logs_user_created
                    ON audit_logs(user_id, id DESC);

                CREATE INDEX IF NOT EXISTS idx_audit_logs_event
                    ON audit_logs(event);

                CREATE INDEX IF NOT EXISTS idx_audit_logs_level
                    ON audit_logs(level);
                """
            )

            if "session_account" not in self._table_columns(conn, "users"):
                conn.execute(
                    "ALTER TABLE users ADD COLUMN session_account TEXT NOT NULL DEFAULT ''"
                )

    def _ensure_legacy_migration_user(self, conn: sqlite3.Connection, now_iso: str) -> int:
        existing = conn.execute("SELECT id FROM users ORDER BY id ASC LIMIT 1").fetchone()
        if existing:
            return int(existing["id"])

        state_rows = conn.execute("SELECT key, value FROM app_state").fetchall()
        state = {str(r["key"]): str(r["value"]) for r in state_rows}
        kill_val = 1 if state.get("kill_switch") == "1" else 0
        sess_status = state.get("session_status", "unknown")
        sess_checked = state.get("session_checked_at", "")
        sess_detail = state.get("session_detail", "Not checked yet")

        cur = conn.execute(
            """
            INSERT INTO users (
                username, password_hash, role, enabled, kill_switch,
                session_status, session_checked_at, session_detail,
                telegram_chat_id, created_at, updated_at
            ) VALUES ('admin', '', 'admin', 1, ?, ?, ?, ?, '', ?, ?)
            """,
            (kill_val, sess_status, sess_checked, sess_detail, now_iso, now_iso),
        )
        uid = int(cur.lastrowid)
        conn.execute(
            """
            INSERT INTO app_state(key, value, updated_at)
            VALUES ('legacy_placeholder_user_id', ?, ?)
            ON CONFLICT(key) DO UPDATE
                SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (str(uid), now_iso),
        )
        return uid

    @staticmethod
    def _migrate_legacy_orders_table(conn: sqlite3.Connection, legacy_user_id: int) -> None:
        conn.executescript(
            """
            CREATE TABLE orders_v2 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                order_key TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL CHECK(side IN ('buy', 'sell')),
                quantity INTEGER NOT NULL CHECK(quantity > 0),
                price INTEGER NOT NULL CHECK(price > 0),
                max_total_value INTEGER NOT NULL CHECK(max_total_value > 0),
                execute_at TEXT NOT NULL,
                execute_at_ms INTEGER NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                dry_run INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'PENDING',
                notes TEXT NOT NULL DEFAULT '',
                scheduled_trigger_at TEXT,
                actual_trigger_at TEXT,
                completed_at TEXT,
                trigger_drift_ms REAL,
                exec_duration_ms REAL,
                last_error TEXT,
                prewarm_screenshot TEXT,
                result_screenshot TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(user_id, order_key)
            );
            """
        )
        conn.execute(
            """
            INSERT INTO orders_v2 (
                id, user_id, order_key, symbol, side, quantity, price, max_total_value,
                execute_at, execute_at_ms, enabled, dry_run, status, notes,
                scheduled_trigger_at, actual_trigger_at, completed_at,
                trigger_drift_ms, exec_duration_ms, last_error,
                prewarm_screenshot, result_screenshot, created_at, updated_at
            )
            SELECT
                id, ?, order_key, symbol, side, quantity, price, max_total_value,
                execute_at, execute_at_ms, enabled, dry_run, status, notes,
                scheduled_trigger_at, actual_trigger_at, completed_at,
                trigger_drift_ms, exec_duration_ms, last_error,
                prewarm_screenshot, result_screenshot, created_at, updated_at
            FROM orders
            """,
            (legacy_user_id,),
        )
        conn.executescript(
            """
            DROP TABLE orders;
            ALTER TABLE orders_v2 RENAME TO orders;
            CREATE INDEX IF NOT EXISTS idx_orders_status_exec
                ON orders(status, execute_at_ms);
            CREATE INDEX IF NOT EXISTS idx_orders_user_exec
                ON orders(user_id, execute_at_ms, id);
            """
        )

    @staticmethod
    def _row_to_user(row: sqlite3.Row) -> UserRecord:
        return UserRecord(
            id=int(row["id"]),
            username=str(row["username"]),
            password_hash=str(row["password_hash"] or ""),
            role=row["role"],
            enabled=bool(row["enabled"]),
            kill_switch=bool(row["kill_switch"]),
            session_status=str(row["session_status"] or "unknown"),
            session_checked_at=str(row["session_checked_at"] or ""),
            session_detail=str(row["session_detail"] or "Not checked yet"),
            telegram_chat_id=str(row["telegram_chat_id"] or ""),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_order(row: sqlite3.Row) -> OrderRecord:
        return OrderRecord(
            id=int(row["id"]),
            user_id=int(row["user_id"]),
            username=str(row["username"]),
            order_key=str(row["order_key"]),
            symbol=str(row["symbol"]),
            side=row["side"],
            quantity=int(row["quantity"]),
            price=int(row["price"]),
            max_total_value=int(row["max_total_value"]),
            execute_at=str(row["execute_at"]),
            execute_at_ms=int(row["execute_at_ms"]),
            enabled=bool(row["enabled"]),
            dry_run=bool(row["dry_run"]),
            status=row["status"],
            notes=row["notes"] or "",
            scheduled_trigger_at=row["scheduled_trigger_at"],
            actual_trigger_at=row["actual_trigger_at"],
            completed_at=row["completed_at"],
            trigger_drift_ms=row["trigger_drift_ms"],
            exec_duration_ms=row["exec_duration_ms"],
            last_error=row["last_error"],
            prewarm_screenshot=row["prewarm_screenshot"],
            result_screenshot=row["result_screenshot"],
            retry_max_attempts=int(row["retry_max_attempts"]),
            retry_window_ms=int(row["retry_window_ms"]),
            retry_interval_ms=int(row["retry_interval_ms"]),
            submit_attempts=int(row["submit_attempts"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    # ------------------------------------------------------------------
    # User & Multi-Tenant Account Management
    # ------------------------------------------------------------------

    def bootstrap_env_admin(
        self,
        username: str,
        password_hash: str,
        fallback_password: str = "",
    ) -> UserRecord | None:
        """Seed or finalize the initial admin account from .env settings if needed."""
        clean_username = normalize_username(username)
        effective_hash = password_hash.strip()
        if not effective_hash and fallback_password:
            effective_hash = hash_password(fallback_password, min_length=1)

        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            placeholder_row = conn.execute(
                "SELECT value FROM app_state WHERE key = 'legacy_placeholder_user_id'"
            ).fetchone()
            if placeholder_row:
                placeholder_id = int(placeholder_row["value"])
                conn.execute(
                    """
                    UPDATE users
                    SET username = ?,
                        password_hash = CASE WHEN ? != '' THEN ? ELSE password_hash END,
                        role = 'admin',
                        enabled = 1,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (clean_username, effective_hash, effective_hash, now_iso, placeholder_id),
                )
                conn.execute("DELETE FROM app_state WHERE key = 'legacy_placeholder_user_id'")
                row = conn.execute("SELECT * FROM users WHERE id = ?", (placeholder_id,)).fetchone()
                return self._row_to_user(row) if row else None

            count_row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
            if int(count_row["cnt"]) == 0:
                if not effective_hash:
                    return None
                cur = conn.execute(
                    """
                    INSERT INTO users (
                        username, password_hash, role, enabled, kill_switch,
                        session_status, session_checked_at, session_detail,
                        telegram_chat_id, created_at, updated_at
                    ) VALUES (?, ?, 'admin', 1, 0, 'unknown', '', 'Not checked yet', '', ?, ?)
                    """,
                    (clean_username, effective_hash, now_iso, now_iso),
                )
                row = conn.execute(
                    "SELECT * FROM users WHERE id = ?", (int(cur.lastrowid),)
                ).fetchone()
                return self._row_to_user(row) if row else None

            row = conn.execute(
                "SELECT * FROM users WHERE username = ?", (clean_username,)
            ).fetchone()
            return self._row_to_user(row) if row else None

    def has_configured_users(self) -> bool:
        """Return True if at least one enabled user has a non-empty password hash."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM users WHERE enabled = 1 AND password_hash != '' LIMIT 1"
            ).fetchone()
        return row is not None

    def create_user(
        self,
        username: str,
        password_hash: str,
        *,
        role: UserRole = "user",
        enabled: bool = True,
        telegram_chat_id: str = "",
    ) -> UserRecord:
        clean_username = normalize_username(username)
        clean_hash = password_hash.strip()
        if not clean_hash:
            raise ValueError("Password hash cannot be empty")
        if role not in ("admin", "user"):
            raise ValueError("Role must be 'admin' or 'user'")
        clean_tg = normalize_telegram_chat_id(telegram_chat_id)
        now_iso = now_tehran().isoformat()

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT 1 FROM users WHERE username = ?", (clean_username,)
            ).fetchone()
            if existing:
                raise ValueError(f"Username {clean_username!r} already exists")
            cur = conn.execute(
                """
                INSERT INTO users (
                    username, password_hash, role, enabled, kill_switch,
                    session_status, session_checked_at, session_detail,
                    telegram_chat_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 0, 'unknown', '', 'Not checked yet', ?, ?, ?)
                """,
                (
                    clean_username,
                    clean_hash,
                    role,
                    int(enabled),
                    clean_tg,
                    now_iso,
                    now_iso,
                ),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (int(cur.lastrowid),)).fetchone()
        assert row is not None
        return self._row_to_user(row)

    def get_user_by_id(self, user_id: int) -> UserRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return self._row_to_user(row) if row else None

    def get_user_by_username(self, username: str) -> UserRecord | None:
        cleaned = username.strip().lower()
        if not cleaned:
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (cleaned,)).fetchone()
        return self._row_to_user(row) if row else None

    def list_users(self) -> list[UserRecord]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
        return [self._row_to_user(r) for r in rows]

    def count_enabled_admins(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin' AND enabled = 1"
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def update_user_password(self, user_id: int, password_hash: str) -> UserRecord | None:
        clean_hash = password_hash.strip()
        if not clean_hash:
            raise ValueError("Password hash cannot be empty")
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                (clean_hash, now_iso, user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return self._row_to_user(row) if row else None

    def update_user_telegram(self, user_id: int, telegram_chat_id: str) -> UserRecord | None:
        clean_tg = normalize_telegram_chat_id(telegram_chat_id)
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET telegram_chat_id = ?, updated_at = ? WHERE id = ?",
                (clean_tg, now_iso, user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return self._row_to_user(row) if row else None

    def set_user_enabled(self, user_id: int, enabled: bool) -> UserRecord | None:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET enabled = ?, updated_at = ? WHERE id = ?",
                (int(enabled), now_iso, user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return self._row_to_user(row) if row else None

    def set_user_role(self, user_id: int, role: UserRole) -> UserRecord | None:
        if role not in ("admin", "user"):
            raise ValueError("Role must be 'admin' or 'user'")
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET role = ?, updated_at = ? WHERE id = ?",
                (role, now_iso, user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return self._row_to_user(row) if row else None

    def delete_user(self, user_id: int) -> bool:
        """Delete user only if they have no locked submitted/in-flight/unknown orders."""
        with self._connect() as conn:
            locked = conn.execute(
                """
                SELECT 1 FROM orders
                WHERE user_id = ? AND status IN ('SUBMITTING', 'SUBMITTED', 'UNKNOWN')
                LIMIT 1
                """,
                (user_id,),
            ).fetchone()
            if locked:
                return False
            cur = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            return cur.rowcount == 1

    def get_user_order_counts(self) -> dict[int, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT user_id, COUNT(*) AS cnt FROM orders GROUP BY user_id"
            ).fetchall()
        return {int(r["user_id"]): int(r["cnt"]) for r in rows}

    def user_owns_artifact(self, user_id: int, filename: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM orders
                WHERE user_id = ? AND (prewarm_screenshot = ? OR result_screenshot = ?)
                LIMIT 1
                """,
                (user_id, filename, filename),
            ).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # Audit Logs & Per-User State
    # ------------------------------------------------------------------

    def add_audit_log(
        self,
        event: str,
        *,
        user_id: int | None = None,
        level: str = "INFO",
        order_key: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        now_iso = now_tehran().isoformat()
        details_json = json.dumps(details, ensure_ascii=False) if details else None
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_logs(user_id, created_at, level, order_key, event, details_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, now_iso, level.upper(), order_key, event, details_json),
            )

    @staticmethod
    def _build_audit_log_where(
        *,
        user_id: int | None = None,
        system_only: bool = False,
        level: str | None = None,
        event: str | None = None,
        query: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        include_username_search: bool = False,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if user_id is not None:
            clauses.append("a.user_id = ?")
            params.append(user_id)
        elif system_only:
            clauses.append("a.user_id IS NULL")

        clean_level = (level or "").strip().upper()
        if clean_level == "ERROR":
            clauses.append("UPPER(a.level) IN ('ERROR', 'CRITICAL')")
        elif clean_level in ("WARNING", "WARN"):
            clauses.append("UPPER(a.level) IN ('WARNING', 'WARN')")
        elif clean_level:
            clauses.append("UPPER(a.level) = ?")
            params.append(clean_level)

        clean_event = (event or "").strip()
        if clean_event:
            clauses.append("a.event = ?")
            params.append(clean_event)

        clean_q = (query or "").strip()
        if clean_q:
            pattern = f"%{_escape_like(clean_q.lower())}%"
            search_cols = [
                "LOWER(a.event) LIKE ? ESCAPE '\\'",
                "LOWER(COALESCE(a.order_key, '')) LIKE ? ESCAPE '\\'",
                "LOWER(COALESCE(a.details_json, '')) LIKE ? ESCAPE '\\'",
            ]
            if include_username_search:
                search_cols.append("LOWER(COALESCE(u.username, '')) LIKE ? ESCAPE '\\'")
            clauses.append(f"({' OR '.join(search_cols)})")
            params.extend([pattern] * len(search_cols))

        clean_from = (date_from or "").strip()
        if clean_from:
            clauses.append("substr(a.created_at, 1, 10) >= ?")
            params.append(clean_from)

        clean_to = (date_to or "").strip()
        if clean_to:
            clauses.append("substr(a.created_at, 1, 10) <= ?")
            params.append(clean_to)

        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return where_sql, params

    def list_audit_logs(
        self,
        *,
        user_id: int | None = None,
        system_only: bool = False,
        level: str | None = None,
        event: str | None = None,
        query: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        include_username_search: bool = False,
        limit: int | None = 100,
    ) -> list[AuditLogRecord]:
        """Newest first. ``limit=None`` returns every matching row (admin export)."""
        where_sql, params = self._build_audit_log_where(
            user_id=user_id,
            system_only=system_only,
            level=level,
            event=event,
            query=query,
            date_from=date_from,
            date_to=date_to,
            include_username_search=include_username_search,
        )
        sql = (
            "SELECT a.*, u.username AS username "
            "FROM audit_logs a "
            "LEFT JOIN users u ON u.id = a.user_id"
            f"{where_sql} "
            "ORDER BY a.id DESC"
        )
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            AuditLogRecord(
                id=int(r["id"]),
                user_id=int(r["user_id"]) if r["user_id"] is not None else None,
                created_at=str(r["created_at"]),
                level=str(r["level"]),
                order_key=r["order_key"],
                event=str(r["event"]),
                details_json=r["details_json"],
                username=str(r["username"]) if r["username"] is not None else None,
            )
            for r in rows
        ]

    def count_audit_logs(
        self,
        *,
        user_id: int | None = None,
        system_only: bool = False,
        level: str | None = None,
        event: str | None = None,
        query: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        include_username_search: bool = False,
    ) -> int:
        where_sql, params = self._build_audit_log_where(
            user_id=user_id,
            system_only=system_only,
            level=level,
            event=event,
            query=query,
            date_from=date_from,
            date_to=date_to,
            include_username_search=include_username_search,
        )
        sql = (
            "SELECT COUNT(*) AS cnt "
            "FROM audit_logs a "
            "LEFT JOIN users u ON u.id = a.user_id"
            f"{where_sql}"
        )
        with self._connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row["cnt"]) if row else 0

    def list_audit_event_names(self, *, user_id: int | None = None) -> list[str]:
        sql = "SELECT DISTINCT event FROM audit_logs"
        params: list[Any] = []
        if user_id is not None:
            sql += " WHERE user_id = ?"
            params.append(user_id)
        sql += " ORDER BY event ASC"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [str(r["event"]) for r in rows]

    def get_state(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_state(self, key: str, value: str) -> None:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO app_state(key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE
                    SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now_iso),
            )

    def get_runtime_execution_settings(self) -> dict[str, Any]:
        """Read runtime execution timing overrides from app_state."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT key, value FROM app_state
                WHERE key IN (
                    'open_click_mode',
                    'compensate_broker_clock_offset',
                    'open_click_lead_enabled',
                    'open_click_lead_safety_margin_ms',
                    'open_click_lead_estimator',
                    'open_click_lead_include_one_way',
                    'open_target_bias_ms',
                    'runtime_open_click_mode',
                    'runtime_compensate_broker_clock_offset',
                    'runtime_open_click_lead_enabled',
                    'runtime_open_click_lead_safety_margin_ms',
                    'runtime_open_click_lead_estimator',
                    'runtime_open_click_lead_include_one_way',
                    'runtime_open_target_bias_ms'
                )
                """
            ).fetchall()
        data = {str(r["key"]): str(r["value"]).strip().lower() for r in rows}
        out: dict[str, Any] = {}
        mode = data.get("open_click_mode", "")
        if mode not in ("direct_http", "in_page_fetch", "in_page", "single", "pair"):
            mode = data.get("runtime_open_click_mode", "")
        if mode == "pair":
            logger.warning(
                "Stored open_click_mode='pair' has been removed; coercing to 'in_page'."
            )
            out["open_click_mode"] = "in_page"
        elif mode in ("direct_http", "in_page_fetch", "in_page", "single"):
            out["open_click_mode"] = mode
        comp = data.get("compensate_broker_clock_offset", "")
        if comp not in ("true", "false"):
            comp = data.get("runtime_compensate_broker_clock_offset", "")
        if comp in ("true", "false"):
            out["compensate_broker_clock_offset"] = comp == "true"
        lead = data.get("open_click_lead_enabled", "")
        if lead not in ("true", "false"):
            lead = data.get("runtime_open_click_lead_enabled", "")
        if lead in ("true", "false"):
            out["open_click_lead_enabled"] = (
                False if out.get("open_click_mode") == "single" else (lead == "true")
            )
        margin_raw = data.get("open_click_lead_safety_margin_ms", "")
        if not margin_raw:
            margin_raw = data.get("runtime_open_click_lead_safety_margin_ms", "")
        if margin_raw:
            try:
                margin_val = int(margin_raw)
            except ValueError:
                margin_val = -1
            if 0 <= margin_val <= 200:
                out["open_click_lead_safety_margin_ms"] = margin_val
        estimator_raw = data.get("open_click_lead_estimator", "")
        if estimator_raw not in ("min", "median"):
            estimator_raw = data.get("runtime_open_click_lead_estimator", "")
        if estimator_raw in ("min", "median"):
            out["open_click_lead_estimator"] = estimator_raw
        include_one_way = data.get("open_click_lead_include_one_way", "")
        if include_one_way not in ("true", "false"):
            include_one_way = data.get("runtime_open_click_lead_include_one_way", "")
        if include_one_way in ("true", "false"):
            out["open_click_lead_include_one_way"] = include_one_way == "true"
        bias_raw = data.get("open_target_bias_ms", "")
        if not bias_raw:
            bias_raw = data.get("runtime_open_target_bias_ms", "")
        if bias_raw:
            bias_val: int | None
            try:
                bias_val = int(bias_raw)
            except ValueError:
                bias_val = None
            if bias_val is not None and -200 <= bias_val <= 200:
                out["open_target_bias_ms"] = bias_val
        return out

    def set_runtime_execution_settings(
        self,
        *,
        open_click_mode: str,
        compensate_broker_clock_offset: bool,
        open_click_lead_enabled: bool | None = None,
        open_click_lead_safety_margin_ms: int | None = None,
        open_click_lead_estimator: str | None = None,
        open_click_lead_include_one_way: bool | None = None,
        open_target_bias_ms: int | None = None,
    ) -> None:
        """Atomically persist runtime execution settings to app_state."""
        mode = open_click_mode.strip().lower()
        if mode not in ("direct_http", "in_page_fetch", "in_page", "single"):
            raise ValueError(f"Unsupported open_click_mode: {open_click_mode!r}")
        if open_click_lead_safety_margin_ms is not None and (
            isinstance(open_click_lead_safety_margin_ms, bool)
            or not isinstance(open_click_lead_safety_margin_ms, int)
            or not (0 <= open_click_lead_safety_margin_ms <= 200)
        ):
            raise ValueError(
                "open_click_lead_safety_margin_ms must be an integer between 0 and 200"
            )
        estimator_clean: str | None = None
        if open_click_lead_estimator is not None:
            estimator_clean = open_click_lead_estimator.strip().lower()
            if estimator_clean not in ("min", "median"):
                raise ValueError(
                    f"Unsupported open_click_lead_estimator: {open_click_lead_estimator!r}"
                )
        if open_target_bias_ms is not None and (
            isinstance(open_target_bias_ms, bool)
            or not isinstance(open_target_bias_ms, int)
            or not (-200 <= open_target_bias_ms <= 200)
        ):
            raise ValueError(
                "open_target_bias_ms must be an integer between -200 and 200"
            )
        now_iso = now_tehran().isoformat()
        pairs: list[tuple[str, str]] = [
            ("open_click_mode", mode),
            (
                "compensate_broker_clock_offset",
                "true" if compensate_broker_clock_offset else "false",
            ),
        ]
        if open_click_lead_enabled is not None:
            effective_lead = False if mode == "single" else bool(open_click_lead_enabled)
            pairs.append(
                (
                    "open_click_lead_enabled",
                    "true" if effective_lead else "false",
                )
            )
        if open_click_lead_safety_margin_ms is not None:
            pairs.append(
                (
                    "open_click_lead_safety_margin_ms",
                    str(open_click_lead_safety_margin_ms),
                )
            )
        if estimator_clean is not None:
            pairs.append(("open_click_lead_estimator", estimator_clean))
        if open_click_lead_include_one_way is not None:
            pairs.append(
                (
                    "open_click_lead_include_one_way",
                    "true" if open_click_lead_include_one_way else "false",
                )
            )
        if open_target_bias_ms is not None:
            pairs.append(("open_target_bias_ms", str(open_target_bias_ms)))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for k, v in pairs:
                conn.execute(
                    """
                    INSERT INTO app_state(key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE
                        SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (k, v, now_iso),
                )

    @staticmethod
    def _broker_clock_status_from_rows(rows: list[sqlite3.Row] | list) -> BrokerClockStatus:
        data = {str(r["key"]): str(r["value"]) for r in rows}
        raw_offset = data.get("broker_clock_offset_ms", "").strip()
        raw_rtt = data.get("broker_clock_rtt_ms", "").strip()
        raw_src = data.get("broker_clock_source", "unavailable").strip()
        src: BrokerClockSource = "unavailable"
        if raw_src == "oms-server-time":
            src = "oms-server-time"
        elif raw_src == "http-date-edge":
            src = "http-date-edge"
        elif raw_src == "http-date":
            src = "http-date"
        offset_val = float(raw_offset) if raw_offset else None
        rtt_val = float(raw_rtt) if raw_rtt else None
        warning = data.get("broker_clock_warning", "").strip() or None
        return BrokerClockStatus(
            offset_ms=offset_val,
            rtt_ms=rtt_val,
            source=src,
            checked_at=data.get("broker_clock_checked_at", ""),
            warning=warning,
        )

    @staticmethod
    def _fresh_edge_protects(existing: BrokerClockStatus) -> bool:
        """True when a stored high-precision clock sample is still within Comp freshness."""
        if (
            existing.source not in HIGH_PRECISION_CLOCK_SOURCES
            or existing.offset_ms is None
            or not existing.checked_at
        ):
            return False
        try:
            checked_dt = datetime.fromisoformat(existing.checked_at)
            if checked_dt.tzinfo is None:
                checked_dt = checked_dt.replace(tzinfo=now_tehran().tzinfo)
            age_s = (now_tehran() - checked_dt).total_seconds()
            return -60 <= age_s <= BROKER_CLOCK_STATUS_FRESHNESS_S
        except Exception:
            return False

    def set_broker_clock_status(self, status: BrokerClockStatus) -> tuple[BrokerClockStatus, bool]:
        """Persist broker clock sample. Coarse probes never displace a fresh high-precision sample.

        Returns ``(stored_status, wrote)``. Atomic vs interleaved probe completions.
        """
        now_iso = now_tehran().isoformat()
        pairs = (
            (
                "broker_clock_offset_ms",
                "" if status.offset_ms is None else f"{status.offset_ms:.2f}",
            ),
            (
                "broker_clock_rtt_ms",
                "" if status.rtt_ms is None else f"{status.rtt_ms:.2f}",
            ),
            ("broker_clock_source", status.source),
            ("broker_clock_checked_at", status.checked_at),
            ("broker_clock_warning", status.warning or ""),
        )
        with self._connect() as conn:
            # Serialize read+decide+write so a late coarse completion cannot
            # clobber a high-precision sample that landed while it was in flight.
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT key, value FROM app_state
                WHERE key IN (
                    'broker_clock_offset_ms',
                    'broker_clock_rtt_ms',
                    'broker_clock_source',
                    'broker_clock_checked_at',
                    'broker_clock_warning'
                )
                """
            ).fetchall()
            existing = self._broker_clock_status_from_rows(rows)
            if (
                status.source not in HIGH_PRECISION_CLOCK_SOURCES
                and self._fresh_edge_protects(existing)
            ):
                return existing, False
            for k, v in pairs:
                conn.execute(
                    """
                    INSERT INTO app_state(key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE
                        SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (k, v, now_iso),
                )
        return status, True

    def get_broker_clock_status(self) -> BrokerClockStatus:
        """Read latest stored EasyTrader HTTP Date offset measurement."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT key, value FROM app_state
                WHERE key IN (
                    'broker_clock_offset_ms',
                    'broker_clock_rtt_ms',
                    'broker_clock_source',
                    'broker_clock_checked_at',
                    'broker_clock_warning'
                )
                """
            ).fetchall()
        return self._broker_clock_status_from_rows(rows)

    def is_kill_switch_active(self, user_id: int) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT kill_switch FROM users WHERE id = ?", (user_id,)
            ).fetchone()
        return bool(row["kill_switch"]) if row else True

    def set_kill_switch(self, user_id: int, active: bool) -> None:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET kill_switch = ?, updated_at = ? WHERE id = ?",
                (int(active), now_iso, user_id),
            )
        self.add_audit_log(
            "kill_switch_toggled",
            user_id=user_id,
            level="WARNING" if active else "INFO",
            details={"active": active},
        )

    def set_session_health(
        self, user_id: int, status: str, detail: str, *, account: str | None = None
    ) -> None:
        """Update session health. ``account=None`` keeps the stored broker label."""
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE users
                SET session_status = ?,
                    session_checked_at = ?,
                    session_detail = ?,
                    session_account = COALESCE(?, session_account),
                    updated_at = ?
                WHERE id = ?
                """,
                (status, now_iso, detail, account, now_iso, user_id),
            )

    def get_session_health(self, user_id: int) -> dict[str, str]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT session_status, session_checked_at, session_detail, session_account
                FROM users WHERE id = ?
                """,
                (user_id,),
            ).fetchone()
        if not row:
            return {
                "status": "unknown",
                "checked_at": "",
                "detail": "User not found",
                "account": "",
            }
        return {
            "status": str(row["session_status"] or "unknown"),
            "checked_at": str(row["session_checked_at"] or ""),
            "detail": str(row["session_detail"] or "Not checked yet"),
            "account": str(row["session_account"] or ""),
        }

    # ------------------------------------------------------------------
    # Multi-Tenant Orders & Idempotent Execution Claims
    # ------------------------------------------------------------------

    def list_orders(
        self,
        *,
        user_id: int | None = None,
        newest_first: bool = False,
    ) -> list[OrderRecord]:
        direction = "DESC" if newest_first else "ASC"
        where_clause = "WHERE o.user_id = ?" if user_id is not None else ""
        params: tuple[int, ...] = (user_id,) if user_id is not None else ()
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT o.*, u.username
                FROM orders o
                JOIN users u ON u.id = o.user_id
                {where_clause}
                ORDER BY o.execute_at_ms {direction}, o.id {direction}
                """,
                params,
            ).fetchall()
        return [self._row_to_order(r) for r in rows]

    def get_order(self, user_id: int, order_key: str) -> OrderRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT o.*, u.username
                FROM orders o
                JOIN users u ON u.id = o.user_id
                WHERE o.user_id = ? AND o.order_key = ?
                """,
                (user_id, order_key),
            ).fetchone()
        return self._row_to_order(row) if row else None

    def list_pending_enabled_orders(self) -> list[OrderRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT o.*, u.username
                FROM orders o
                JOIN users u ON u.id = o.user_id
                WHERE u.enabled = 1
                  AND o.enabled = 1
                  AND o.status IN ('PENDING', 'PREWARMING', 'PREWARMED')
                ORDER BY o.execute_at_ms ASC, o.id ASC
                """
            ).fetchall()
        return [self._row_to_order(r) for r in rows]

    def create_or_update_order(
        self,
        user_id: int,
        order: OrderInput,
        *,
        default_max_order_value: int,
        allow_update_editable: bool = True,
        default_retry_max_attempts: int = 1,
        default_retry_window_ms: int = 0,
        default_retry_interval_ms: int = 350,
        min_symbol_order_interval_ms: int = 350,
        max_allowed_retry_attempts: int = 30,
        max_allowed_retry_window_ms: int = 30_000,
    ) -> Literal["inserted", "updated", "skipped_locked"]:
        max_cap = order.resolve_max_total_value(default_max_order_value)
        retry_attempts, retry_window, retry_interval = order.resolve_retry_policy(
            default_max_attempts=default_retry_max_attempts,
            default_window_ms=default_retry_window_ms,
            default_interval_ms=default_retry_interval_ms,
            min_symbol_interval_ms=min_symbol_order_interval_ms,
            max_allowed_attempts=max_allowed_retry_attempts,
            max_allowed_window_ms=max_allowed_retry_window_ms,
        )
        exec_iso = order.execute_at.isoformat()
        exec_ms = to_epoch_ms(order.execute_at)
        now_iso = now_tehran().isoformat()

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT status FROM orders WHERE user_id = ? AND order_key = ?",
                (user_id, order.order_id),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO orders (
                        user_id, order_key, symbol, side, quantity, price, max_total_value,
                        execute_at, execute_at_ms, enabled, dry_run, status, notes,
                        retry_max_attempts, retry_window_ms, retry_interval_ms, submit_attempts,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        user_id,
                        order.order_id,
                        order.symbol,
                        order.side,
                        order.quantity,
                        order.price,
                        max_cap,
                        exec_iso,
                        exec_ms,
                        int(order.enabled),
                        int(order.dry_run),
                        order.notes,
                        retry_attempts,
                        retry_window,
                        retry_interval,
                        now_iso,
                        now_iso,
                    ),
                )
                return "inserted"

            current_status = existing["status"]
            if not allow_update_editable or current_status not in EDITABLE_STATUSES:
                return "skipped_locked"

            conn.execute(
                """
                UPDATE orders
                SET symbol = ?, side = ?, quantity = ?, price = ?, max_total_value = ?,
                    execute_at = ?, execute_at_ms = ?, enabled = ?, dry_run = ?,
                    status = 'PENDING', notes = ?, last_error = NULL,
                    scheduled_trigger_at = NULL, actual_trigger_at = NULL,
                    completed_at = NULL, trigger_drift_ms = NULL, exec_duration_ms = NULL,
                    retry_max_attempts = ?, retry_window_ms = ?, retry_interval_ms = ?,
                    submit_attempts = 0, updated_at = ?
                WHERE user_id = ? AND order_key = ?
                  AND status IN ('PENDING', 'FAILED', 'CANCELLED')
                """,
                (
                    order.symbol,
                    order.side,
                    order.quantity,
                    order.price,
                    max_cap,
                    exec_iso,
                    exec_ms,
                    int(order.enabled),
                    int(order.dry_run),
                    order.notes,
                    retry_attempts,
                    retry_window,
                    retry_interval,
                    now_iso,
                    user_id,
                    order.order_id,
                ),
            )
            return "updated"

    def import_orders(
        self,
        user_id: int,
        orders: list[OrderInput],
        *,
        default_max_order_value: int,
        default_retry_max_attempts: int = 1,
        default_retry_window_ms: int = 0,
        default_retry_interval_ms: int = 350,
        min_symbol_order_interval_ms: int = 350,
        max_allowed_retry_attempts: int = 30,
        max_allowed_retry_window_ms: int = 30_000,
    ) -> ImportSummary:
        inserted: list[str] = []
        updated: list[str] = []
        skipped: list[str] = []
        for item in orders:
            outcome = self.create_or_update_order(
                user_id,
                item,
                default_max_order_value=default_max_order_value,
                default_retry_max_attempts=default_retry_max_attempts,
                default_retry_window_ms=default_retry_window_ms,
                default_retry_interval_ms=default_retry_interval_ms,
                min_symbol_order_interval_ms=min_symbol_order_interval_ms,
                max_allowed_retry_attempts=max_allowed_retry_attempts,
                max_allowed_retry_window_ms=max_allowed_retry_window_ms,
            )
            if outcome == "inserted":
                inserted.append(item.order_id)
            elif outcome == "updated":
                updated.append(item.order_id)
            else:
                skipped.append(item.order_id)

        self.add_audit_log(
            "orders_imported",
            user_id=user_id,
            details={"inserted": inserted, "updated": updated, "skipped_locked": skipped},
        )
        return ImportSummary(inserted=inserted, updated=updated, skipped_locked=skipped)

    def toggle_order_enabled(self, user_id: int, order_key: str) -> OrderRecord | None:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE orders
                SET enabled = CASE WHEN enabled = 1 THEN 0 ELSE 1 END,
                    updated_at = ?
                WHERE user_id = ? AND order_key = ?
                  AND status IN ('PENDING', 'PREWARMED', 'FAILED', 'CANCELLED')
                """,
                (now_iso, user_id, order_key),
            )
        return self.get_order(user_id, order_key)

    def toggle_order_dry_run(self, user_id: int, order_key: str) -> OrderRecord | None:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE orders
                SET dry_run = CASE WHEN dry_run = 1 THEN 0 ELSE 1 END,
                    updated_at = ?
                WHERE user_id = ? AND order_key = ?
                  AND status IN ('PENDING', 'FAILED', 'CANCELLED')
                """,
                (now_iso, user_id, order_key),
            )
        return self.get_order(user_id, order_key)

    def cancel_order(
        self, user_id: int, order_key: str, reason: str = "Cancelled by user"
    ) -> bool:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE orders
                SET status = 'CANCELLED', enabled = 0, last_error = ?, updated_at = ?
                WHERE user_id = ? AND order_key = ?
                  AND status IN ('PENDING', 'PREWARMING', 'PREWARMED')
                """,
                (reason, now_iso, user_id, order_key),
            )
            changed = cur.rowcount == 1
        if changed:
            self.add_audit_log(
                "order_cancelled",
                user_id=user_id,
                order_key=order_key,
                details={"reason": reason},
            )
        return changed

    def delete_order(self, user_id: int, order_key: str) -> bool:
        """Delete only non-locked orders so submitted/unknown audit records remain preserved."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM orders
                WHERE user_id = ? AND order_key = ?
                  AND status NOT IN ('SUBMITTING', 'SUBMITTED', 'UNKNOWN')
                """,
                (user_id, order_key),
            )
            deleted = cur.rowcount == 1
        if deleted:
            self.add_audit_log("order_deleted", user_id=user_id, order_key=order_key)
        return deleted

    def find_nearby_same_symbol_orders(
        self,
        user_id: int,
        symbol: str,
        execute_at_ms: int,
        min_interval_ms: int,
        *,
        exclude_order_key: str | None = None,
    ) -> list[OrderRecord]:
        """Find enabled active orders for same user & symbol within min_interval_ms."""
        target_norm = normalize_symbol_key(symbol)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT o.*, u.username
                FROM orders o
                JOIN users u ON u.id = o.user_id
                WHERE o.user_id = ?
                  AND o.enabled = 1
                  AND o.status IN ('PENDING', 'PREWARMING', 'PREWARMED')
                  AND ABS(o.execute_at_ms - ?) < ?
                ORDER BY o.execute_at_ms ASC, o.id ASC
                """,
                (user_id, execute_at_ms, min_interval_ms),
            ).fetchall()
        matches = [self._row_to_order(r) for r in rows]
        return [
            item
            for item in matches
            if item.order_key != exclude_order_key
            and normalize_symbol_key(item.symbol) == target_norm
        ]

    def reset_failed_or_cancelled(self, user_id: int, order_key: str) -> bool:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE orders
                SET status = 'PENDING', last_error = NULL, submit_attempts = 0, updated_at = ?
                WHERE user_id = ? AND order_key = ? AND status IN ('FAILED', 'CANCELLED')
                """,
                (now_iso, user_id, order_key),
            )
            ok = cur.rowcount == 1
        if ok:
            self.add_audit_log("order_reset_pending", user_id=user_id, order_key=order_key)
        return ok

    def recover_stale_in_flight_orders(self) -> list[str]:
        """On startup, mark stale SUBMITTING as UNKNOWN (never re-run) and PREWARMING as PENDING."""
        now_iso = now_tehran().isoformat()
        recovered: list[str] = []
        per_user: dict[int, list[str]] = {}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT user_id, order_key, status FROM orders "
                "WHERE status IN ('SUBMITTING', 'PREWARMING', 'PREWARMED')"
            ).fetchall()
            for r in rows:
                uid = int(r["user_id"])
                okey = str(r["order_key"])
                st = str(r["status"])
                if st == "SUBMITTING":
                    conn.execute(
                        """
                        UPDATE orders
                        SET status = 'UNKNOWN',
                            last_error = (
                                'Process restarted while SUBMITTING; manual check required'
                            ),
                            updated_at = ?
                        WHERE user_id = ? AND order_key = ? AND status = 'SUBMITTING'
                        """,
                        (now_iso, uid, okey),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE orders
                        SET status = 'PENDING',
                            last_error = 'Reset from PREWARM state after restart',
                            updated_at = ?
                        WHERE user_id = ? AND order_key = ?
                          AND status IN ('PREWARMING', 'PREWARMED')
                        """,
                        (now_iso, uid, okey),
                    )
                item = f"{okey}:{st}"
                recovered.append(f"u{uid}:{item}")
                per_user.setdefault(uid, []).append(item)

        for uid, items in per_user.items():
            self.add_audit_log(
                "startup_recovery",
                user_id=uid,
                level="WARNING",
                details={"recovered": items},
            )
        return recovered

    def claim_for_prewarm(self, user_id: int, order_key: str) -> bool:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE orders
                SET status = 'PREWARMING', updated_at = ?
                WHERE user_id = ? AND order_key = ? AND status = 'PENDING' AND enabled = 1
                """,
                (now_iso, user_id, order_key),
            )
            return cur.rowcount == 1

    def mark_prewarmed(self, user_id: int, order_key: str, screenshot_name: str | None) -> bool:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE orders
                SET status = 'PREWARMED', prewarm_screenshot = ?, updated_at = ?
                WHERE user_id = ? AND order_key = ? AND status = 'PREWARMING'
                """,
                (screenshot_name, now_iso, user_id, order_key),
            )
            return cur.rowcount == 1

    def claim_for_submission(self, user_id: int, order_key: str) -> bool:
        """Atomically claim an enabled order for submission; returns True at most once."""
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE orders
                SET status = 'SUBMITTING', updated_at = ?
                WHERE user_id = ? AND order_key = ?
                  AND status IN ('PENDING', 'PREWARMED')
                  AND enabled = 1
                """,
                (now_iso, user_id, order_key),
            )
            return cur.rowcount == 1

    def try_claim_at_trigger(
        self, user_id: int, order_key: str
    ) -> tuple[bool, OrderRecord | None, str | None]:
        """Atomically verify safety flags & claim an order at trigger T in one transaction."""
        now_iso = now_tehran().isoformat()
        cancel_reason: str | None = None
        cancel_code: str | None = None

        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT o.*, u.username, u.enabled AS user_enabled, u.kill_switch AS user_kill_switch
                FROM orders o
                JOIN users u ON u.id = o.user_id
                WHERE o.user_id = ? AND o.order_key = ?
                """,
                (user_id, order_key),
            ).fetchone()
            if row is None:
                return False, None, "order_disabled"

            if bool(row["user_kill_switch"]):
                cancel_reason = "Aborted at trigger: kill switch active"
                cancel_code = "kill_switch"
            elif not bool(row["user_enabled"]):
                cancel_reason = "Aborted at trigger: user account disabled"
                cancel_code = "user_disabled"
            elif not bool(row["enabled"]):
                cancel_reason = "Aborted at trigger: order disabled"
                cancel_code = "order_disabled"

            if cancel_reason is not None:
                cur = conn.execute(
                    """
                    UPDATE orders
                    SET status = 'CANCELLED', enabled = 0, last_error = ?, updated_at = ?
                    WHERE user_id = ? AND order_key = ?
                      AND status IN ('PENDING', 'PREWARMING', 'PREWARMED')
                    """,
                    (cancel_reason, now_iso, user_id, order_key),
                )
                changed = cur.rowcount == 1
                updated_row = None
            else:
                changed = False
                if row["status"] not in ("PENDING", "PREWARMED"):
                    return False, None, "not_claimable"
                cur = conn.execute(
                    """
                    UPDATE orders
                    SET status = 'SUBMITTING', updated_at = ?
                    WHERE user_id = ? AND order_key = ?
                      AND status IN ('PENDING', 'PREWARMED')
                      AND enabled = 1
                    """,
                    (now_iso, user_id, order_key),
                )
                if cur.rowcount != 1:
                    return False, None, "not_claimable"
                updated_row = conn.execute(
                    """
                    SELECT o.*, u.username
                    FROM orders o
                    JOIN users u ON u.id = o.user_id
                    WHERE o.user_id = ? AND o.order_key = ?
                    """,
                    (user_id, order_key),
                ).fetchone()

        if cancel_reason is not None:
            if changed:
                self.add_audit_log(
                    "order_cancelled",
                    user_id=user_id,
                    order_key=order_key,
                    details={"reason": cancel_reason},
                )
            return False, None, cancel_code

        return True, (self._row_to_order(updated_row) if updated_row else None), None

    def finalize_execution(
        self,
        user_id: int,
        order_key: str,
        *,
        status: Literal["SUBMITTED", "DRY_RUN_DONE", "FAILED", "UNKNOWN", "CANCELLED"],
        scheduled_trigger_at: str | None = None,
        actual_trigger_at: str | None = None,
        completed_at: str | None = None,
        trigger_drift_ms: float | None = None,
        exec_duration_ms: float | None = None,
        last_error: str | None = None,
        result_screenshot: str | None = None,
        submit_attempts: int | None = None,
    ) -> None:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE orders
                SET status = ?,
                    scheduled_trigger_at = COALESCE(?, scheduled_trigger_at),
                    actual_trigger_at = COALESCE(?, actual_trigger_at),
                    completed_at = COALESCE(?, completed_at),
                    trigger_drift_ms = COALESCE(?, trigger_drift_ms),
                    exec_duration_ms = COALESCE(?, exec_duration_ms),
                    last_error = ?,
                    result_screenshot = COALESCE(?, result_screenshot),
                    submit_attempts = COALESCE(?, submit_attempts),
                    updated_at = ?
                WHERE user_id = ? AND order_key = ?
                """,
                (
                    status,
                    scheduled_trigger_at,
                    actual_trigger_at,
                    completed_at or now_iso,
                    trigger_drift_ms,
                    exec_duration_ms,
                    last_error,
                    result_screenshot,
                    submit_attempts,
                    now_iso,
                    user_id,
                    order_key,
                ),
            )
        level = (
            "INFO"
            if status in ("SUBMITTED", "DRY_RUN_DONE")
            else ("WARNING" if status == "CANCELLED" else "ERROR")
        )
        details: dict[str, Any] = {
            "trigger_drift_ms": trigger_drift_ms,
            "exec_duration_ms": exec_duration_ms,
            "error": last_error,
        }
        if submit_attempts is not None:
            details["submit_attempts"] = submit_attempts
        self.add_audit_log(
            f"order_{status.lower()}",
            user_id=user_id,
            level=level,
            order_key=order_key,
            details=details,
        )
