import sqlite3
from pathlib import Path

from lithium_easytrader.auth import hash_password
from lithium_easytrader.config import OrderInput
from lithium_easytrader.ledger import Ledger


def _sample_order(order_id: str = "ord-1") -> OrderInput:
    return OrderInput(
        order_id=order_id,
        symbol="فولاد",
        side="buy",
        quantity=50,
        price=4000,
        execute_at="2026-12-07T08:45:00+03:30",
    )


def test_idempotent_claim_and_locked_import_protection(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.db")
    user = ledger.create_user("alice", hash_password("TestPass1234!"), role="admin")
    summary = ledger.import_orders(
        user.id, [_sample_order("ord-1")], default_max_order_value=1_000_000
    )
    assert summary.inserted == ["ord-1"]

    # Claim once succeeds, second claim fails atomically
    assert ledger.claim_for_submission(user.id, "ord-1") is True
    assert ledger.claim_for_submission(user.id, "ord-1") is False

    ledger.finalize_execution(user.id, "ord-1", status="SUBMITTED")
    order = ledger.get_order(user.id, "ord-1")
    assert order is not None and order.status == "SUBMITTED"

    # Re-importing same order_id must NOT overwrite SUBMITTED status
    summary2 = ledger.import_orders(
        user.id, [_sample_order("ord-1")], default_max_order_value=1_000_000
    )
    assert summary2.skipped_locked == ["ord-1"]
    assert ledger.delete_order(user.id, "ord-1") is False
    # Locked order prevents deleting user
    assert ledger.delete_user(user.id) is False


def test_startup_recovery_moves_submitting_to_unknown(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.db")
    user = ledger.create_user("alice", hash_password("TestPass1234!"))
    ledger.import_orders(
        user.id,
        [_sample_order("in-flight"), _sample_order("prewarmed")],
        default_max_order_value=1_000_000,
    )
    assert ledger.claim_for_submission(user.id, "in-flight") is True
    assert ledger.claim_for_prewarm(user.id, "prewarmed") is True

    recovered = ledger.recover_stale_in_flight_orders()
    assert len(recovered) == 2
    in_flight = ledger.get_order(user.id, "in-flight")
    prewarmed = ledger.get_order(user.id, "prewarmed")
    assert in_flight is not None and in_flight.status == "UNKNOWN"
    assert prewarmed is not None and prewarmed.status == "PENDING"


def test_multi_tenant_isolation_and_same_order_keys(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.db")
    alice = ledger.create_user("alice", hash_password("AlicePass123!"), telegram_chat_id="11111")
    bob = ledger.create_user("bob", hash_password("BobPass1234!"), telegram_chat_id="22222")

    # Both users can independently use the exact same order_key
    s1 = ledger.import_orders(
        alice.id, [_sample_order("open-1")], default_max_order_value=1_000_000
    )
    s2 = ledger.import_orders(
        bob.id, [_sample_order("open-1")], default_max_order_value=1_000_000
    )
    assert s1.inserted == ["open-1"]
    assert s2.inserted == ["open-1"]

    ledger.set_kill_switch(alice.id, True)
    assert ledger.is_kill_switch_active(alice.id) is True
    assert ledger.is_kill_switch_active(bob.id) is False

    ledger.set_session_health(alice.id, "valid", "ok")
    ledger.set_session_health(bob.id, "expired", "login needed")
    assert ledger.get_session_health(alice.id)["status"] == "valid"
    assert ledger.get_session_health(bob.id)["status"] == "expired"

    # Cancelling Bob's order does not touch Alice's order
    assert ledger.cancel_order(bob.id, "open-1") is True
    assert ledger.get_order(alice.id, "open-1").status == "PENDING"  # type: ignore[union-attr]
    assert ledger.get_order(bob.id, "open-1").status == "CANCELLED"  # type: ignore[union-attr]

    # Audit logs are strictly isolated by user_id
    alice_logs = ledger.list_audit_logs(user_id=alice.id)
    bob_logs = ledger.list_audit_logs(user_id=bob.id)
    assert any(log.event == "kill_switch_toggled" for log in alice_logs)
    assert not any(log.event == "kill_switch_toggled" for log in bob_logs)


def test_legacy_single_user_db_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_key TEXT UNIQUE NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            price INTEGER NOT NULL,
            max_total_value INTEGER NOT NULL,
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
        CREATE TABLE audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            level TEXT NOT NULL,
            order_key TEXT,
            event TEXT NOT NULL,
            details_json TEXT
        );
        CREATE TABLE app_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO app_state(key, value, updated_at)
        VALUES ('kill_switch', '1', '2026-01-01T00:00:00+03:30'),
               ('session_status', 'valid', '2026-01-01T00:00:00+03:30'),
               ('session_checked_at', '2026-01-01T00:00:00+03:30', '2026-01-01T00:00:00+03:30'),
               ('session_detail', 'Migrated session', '2026-01-01T00:00:00+03:30');
        INSERT INTO orders (
            order_key, symbol, side, quantity, price, max_total_value,
            execute_at, execute_at_ms, enabled, dry_run, status, notes,
            created_at, updated_at
        ) VALUES (
            'legacy-ord-1', 'فولاد', 'buy', 10, 5000, 100000,
            '2026-12-07T08:45:00+03:30', 1796620500000, 1, 1, 'PENDING', '',
            '2026-01-01T00:00:00+03:30', '2026-01-01T00:00:00+03:30'
        );
        INSERT INTO audit_logs(created_at, level, order_key, event, details_json)
        VALUES ('2026-01-01T00:00:00+03:30', 'INFO', 'legacy-ord-1', 'legacy_event', NULL);
        """
    )
    conn.commit()
    conn.close()

    ledger = Ledger(db_path)
    admin = ledger.bootstrap_env_admin("diaco", hash_password("AdminPass123!"))
    assert admin is not None
    assert admin.username == "diaco"
    assert admin.is_admin is True
    assert admin.kill_switch is True
    assert admin.session_status == "valid"

    migrated_ord = ledger.get_order(admin.id, "legacy-ord-1")
    assert migrated_ord is not None
    assert migrated_ord.username == "diaco"
    migrated_logs = ledger.list_audit_logs(user_id=admin.id)
    assert len(migrated_logs) == 1 and migrated_logs[0].event == "legacy_event"

    # Second user can still insert 'legacy-ord-1' without conflict
    second = ledger.create_user("trader2", hash_password("Trader2Pass!"))
    res = ledger.import_orders(
        second.id, [_sample_order("legacy-ord-1")], default_max_order_value=1_000_000
    )
    assert res.inserted == ["legacy-ord-1"]
