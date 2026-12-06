"""SQLite execution ledger, idempotent state transitions, and audit logging."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from .config import OrderInput, OrderSide
from .timeutil import now_tehran, parse_execute_at, to_epoch_ms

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

EDITABLE_STATUSES = {"PENDING", "FAILED", "CANCELLED"}
ACTIVE_SCHEDULE_STATUSES = {"PENDING", "PREWARMING", "PREWARMED"}
LOCKED_STATUSES = {"SUBMITTING", "SUBMITTED", "DRY_RUN_DONE", "UNKNOWN"}


@dataclass(frozen=True, slots=True)
class OrderRecord:
    """Persisted order row from SQLite."""

    id: int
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

    @property
    def execute_at_dt(self) -> datetime:
        return parse_execute_at(self.execute_at)

    @property
    def total_value(self) -> int:
        return self.quantity * self.price


@dataclass(frozen=True, slots=True)
class AuditLogRecord:
    """Audit event entry stored in SQLite."""

    id: int
    created_at: str
    level: str
    order_key: str | None
    event: str
    details_json: str | None


@dataclass(frozen=True, slots=True)
class ImportSummary:
    """Result of importing orders from YAML."""

    inserted: list[str]
    updated: list[str]
    skipped_locked: list[str]


class Ledger:
    """Thread-safe SQLite ledger enforcing financial idempotency."""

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

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_key TEXT UNIQUE NOT NULL,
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
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_orders_status_exec
                    ON orders(status, execute_at_ms);

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    level TEXT NOT NULL,
                    order_key TEXT,
                    event TEXT NOT NULL,
                    details_json TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_audit_logs_created
                    ON audit_logs(id DESC);

                CREATE TABLE IF NOT EXISTS app_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            now_iso = now_tehran().isoformat()
            conn.execute(
                """
                INSERT OR IGNORE INTO app_state(key, value, updated_at)
                VALUES ('kill_switch', '0', ?),
                       ('session_status', 'unknown', ?),
                       ('session_checked_at', '', ?),
                       ('session_detail', 'Not checked yet', ?)
                """,
                (now_iso, now_iso, now_iso, now_iso),
            )

    @staticmethod
    def _row_to_order(row: sqlite3.Row) -> OrderRecord:
        return OrderRecord(
            id=row["id"],
            order_key=row["order_key"],
            symbol=row["symbol"],
            side=row["side"],
            quantity=row["quantity"],
            price=row["price"],
            max_total_value=row["max_total_value"],
            execute_at=row["execute_at"],
            execute_at_ms=row["execute_at_ms"],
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
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def add_audit_log(
        self,
        event: str,
        *,
        level: str = "INFO",
        order_key: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        now_iso = now_tehran().isoformat()
        details_json = json.dumps(details, ensure_ascii=False) if details else None
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_logs(created_at, level, order_key, event, details_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (now_iso, level.upper(), order_key, event, details_json),
            )

    def list_audit_logs(self, limit: int = 100) -> list[AuditLogRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            AuditLogRecord(
                id=r["id"],
                created_at=r["created_at"],
                level=r["level"],
                order_key=r["order_key"],
                event=r["event"],
                details_json=r["details_json"],
            )
            for r in rows
        ]

    def get_state(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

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

    def is_kill_switch_active(self) -> bool:
        return self.get_state("kill_switch", "0") == "1"

    def set_kill_switch(self, active: bool) -> None:
        self.set_state("kill_switch", "1" if active else "0")
        self.add_audit_log(
            "kill_switch_toggled",
            level="WARNING" if active else "INFO",
            details={"active": active},
        )

    def set_session_health(self, status: str, detail: str) -> None:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            for k, v in (
                ("session_status", status),
                ("session_checked_at", now_iso),
                ("session_detail", detail),
            ):
                conn.execute(
                    """
                    INSERT INTO app_state(key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE
                        SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (k, v, now_iso),
                )

    def get_session_health(self) -> dict[str, str]:
        return {
            "status": self.get_state("session_status", "unknown"),
            "checked_at": self.get_state("session_checked_at", ""),
            "detail": self.get_state("session_detail", "Not checked yet"),
        }

    def list_orders(self) -> list[OrderRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM orders ORDER BY execute_at_ms ASC, id ASC"
            ).fetchall()
        return [self._row_to_order(r) for r in rows]

    def get_order(self, order_key: str) -> OrderRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM orders WHERE order_key = ?", (order_key,)
            ).fetchone()
        return self._row_to_order(row) if row else None

    def list_pending_enabled_orders(self) -> list[OrderRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM orders
                WHERE enabled = 1 AND status IN ('PENDING', 'PREWARMING', 'PREWARMED')
                ORDER BY execute_at_ms ASC, id ASC
                """
            ).fetchall()
        return [self._row_to_order(r) for r in rows]

    def create_or_update_order(
        self,
        order: OrderInput,
        *,
        default_max_order_value: int,
        allow_update_editable: bool = True,
    ) -> Literal["inserted", "updated", "skipped_locked"]:
        max_cap = order.resolve_max_total_value(default_max_order_value)
        exec_iso = order.execute_at.isoformat()
        exec_ms = to_epoch_ms(order.execute_at)
        now_iso = now_tehran().isoformat()

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT status FROM orders WHERE order_key = ?", (order.order_id,)
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO orders (
                        order_key, symbol, side, quantity, price, max_total_value,
                        execute_at, execute_at_ms, enabled, dry_run, status, notes,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?)
                    """,
                    (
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
                    updated_at = ?
                WHERE order_key = ? AND status IN ('PENDING', 'FAILED', 'CANCELLED')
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
                    now_iso,
                    order.order_id,
                ),
            )
            return "updated"

    def import_orders(
        self, orders: list[OrderInput], *, default_max_order_value: int
    ) -> ImportSummary:
        inserted: list[str] = []
        updated: list[str] = []
        skipped: list[str] = []
        for item in orders:
            outcome = self.create_or_update_order(
                item, default_max_order_value=default_max_order_value
            )
            if outcome == "inserted":
                inserted.append(item.order_id)
            elif outcome == "updated":
                updated.append(item.order_id)
            else:
                skipped.append(item.order_id)

        self.add_audit_log(
            "orders_imported",
            details={"inserted": inserted, "updated": updated, "skipped_locked": skipped},
        )
        return ImportSummary(inserted=inserted, updated=updated, skipped_locked=skipped)

    def toggle_order_enabled(self, order_key: str) -> OrderRecord | None:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE orders
                SET enabled = CASE WHEN enabled = 1 THEN 0 ELSE 1 END,
                    updated_at = ?
                WHERE order_key = ? AND status IN ('PENDING', 'PREWARMED', 'FAILED', 'CANCELLED')
                """,
                (now_iso, order_key),
            )
        return self.get_order(order_key)

    def toggle_order_dry_run(self, order_key: str) -> OrderRecord | None:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE orders
                SET dry_run = CASE WHEN dry_run = 1 THEN 0 ELSE 1 END,
                    updated_at = ?
                WHERE order_key = ? AND status IN ('PENDING', 'FAILED', 'CANCELLED')
                """,
                (now_iso, order_key),
            )
        return self.get_order(order_key)

    def cancel_order(self, order_key: str, reason: str = "Cancelled by user") -> bool:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE orders
                SET status = 'CANCELLED', enabled = 0, last_error = ?, updated_at = ?
                WHERE order_key = ? AND status IN ('PENDING', 'PREWARMING', 'PREWARMED')
                """,
                (reason, now_iso, order_key),
            )
            changed = cur.rowcount == 1
        if changed:
            self.add_audit_log("order_cancelled", order_key=order_key, details={"reason": reason})
        return changed

    def delete_order(self, order_key: str) -> bool:
        """Delete only non-locked orders so submitted/unknown audit records remain preserved."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM orders
                WHERE order_key = ? AND status NOT IN ('SUBMITTING', 'SUBMITTED', 'UNKNOWN')
                """,
                (order_key,),
            )
            deleted = cur.rowcount == 1
        if deleted:
            self.add_audit_log("order_deleted", order_key=order_key)
        return deleted

    def reset_failed_or_cancelled(self, order_key: str) -> bool:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE orders
                SET status = 'PENDING', last_error = NULL, updated_at = ?
                WHERE order_key = ? AND status IN ('FAILED', 'CANCELLED')
                """,
                (now_iso, order_key),
            )
            ok = cur.rowcount == 1
        if ok:
            self.add_audit_log("order_reset_pending", order_key=order_key)
        return ok

    def recover_stale_in_flight_orders(self) -> list[str]:
        """On startup, mark stale SUBMITTING as UNKNOWN (never re-run) and PREWARMING as PENDING."""
        now_iso = now_tehran().isoformat()
        recovered: list[str] = []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT order_key, status FROM orders "
                "WHERE status IN ('SUBMITTING', 'PREWARMING', 'PREWARMED')"
            ).fetchall()
            for r in rows:
                okey = r["order_key"]
                st = r["status"]
                if st == "SUBMITTING":
                    conn.execute(
                        """
                        UPDATE orders
                        SET status = 'UNKNOWN',
                            last_error = (
                                'Process restarted while SUBMITTING; manual check required'
                            ),
                            updated_at = ?
                        WHERE order_key = ? AND status = 'SUBMITTING'
                        """,
                        (now_iso, okey),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE orders
                        SET status = 'PENDING',
                            last_error = 'Reset from PREWARM state after restart',
                            updated_at = ?
                        WHERE order_key = ? AND status IN ('PREWARMING', 'PREWARMED')
                        """,
                        (now_iso, okey),
                    )
                recovered.append(f"{okey}:{st}")
        if recovered:
            self.add_audit_log(
                "startup_recovery",
                level="WARNING",
                details={"recovered": recovered},
            )
        return recovered

    def claim_for_prewarm(self, order_key: str) -> bool:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE orders
                SET status = 'PREWARMING', updated_at = ?
                WHERE order_key = ? AND status = 'PENDING' AND enabled = 1
                """,
                (now_iso, order_key),
            )
            return cur.rowcount == 1

    def mark_prewarmed(self, order_key: str, screenshot_name: str | None) -> bool:
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE orders
                SET status = 'PREWARMED', prewarm_screenshot = ?, updated_at = ?
                WHERE order_key = ? AND status = 'PREWARMING'
                """,
                (screenshot_name, now_iso, order_key),
            )
            return cur.rowcount == 1

    def claim_for_submission(self, order_key: str) -> bool:
        """Atomically claim an enabled order for submission; returns True at most once."""
        now_iso = now_tehran().isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE orders
                SET status = 'SUBMITTING', updated_at = ?
                WHERE order_key = ?
                  AND status IN ('PENDING', 'PREWARMED')
                  AND enabled = 1
                """,
                (now_iso, order_key),
            )
            return cur.rowcount == 1

    def finalize_execution(
        self,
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
                    updated_at = ?
                WHERE order_key = ?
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
                    now_iso,
                    order_key,
                ),
            )
        level = "INFO" if status in ("SUBMITTED", "DRY_RUN_DONE") else (
            "WARNING" if status == "CANCELLED" else "ERROR"
        )
        self.add_audit_log(
            f"order_{status.lower()}",
            level=level,
            order_key=order_key,
            details={
                "trigger_drift_ms": trigger_drift_ms,
                "exec_duration_ms": exec_duration_ms,
                "error": last_error,
            },
        )
