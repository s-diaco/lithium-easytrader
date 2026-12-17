import sqlite3
from pathlib import Path

import pytest

from lithium_easytrader.auth import hash_password
from lithium_easytrader.config import OrderInput
from lithium_easytrader.ledger import Ledger
from lithium_easytrader.timeutil import BrokerClockStatus, now_tehran, to_epoch_ms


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
    assert ledger.get_session_health(alice.id)["account"] == ""

    ledger.set_session_health(alice.id, "valid", "ok", account="کاربر آزمایشی")
    assert ledger.get_session_health(alice.id)["account"] == "کاربر آزمایشی"
    ledger.set_session_health(alice.id, "valid", "rechecked")
    assert ledger.get_session_health(alice.id)["account"] == "کاربر آزمایشی"
    ledger.set_session_health(alice.id, "valid", "cleared", account="")
    assert ledger.get_session_health(alice.id)["account"] == ""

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


def test_retry_column_migration_atomic_claim_and_nearby_symbol_check(tmp_path: Path) -> None:
    db_path = tmp_path / "pre_retry_v2.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL DEFAULT '',
            role TEXT NOT NULL DEFAULT 'user',
            enabled INTEGER NOT NULL DEFAULT 1,
            kill_switch INTEGER NOT NULL DEFAULT 0,
            session_status TEXT NOT NULL DEFAULT 'unknown',
            session_checked_at TEXT NOT NULL DEFAULT '',
            session_detail TEXT NOT NULL DEFAULT 'Not checked yet',
            telegram_chat_id TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            order_key TEXT NOT NULL,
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
            updated_at TEXT NOT NULL,
            UNIQUE(user_id, order_key)
        );
        CREATE TABLE app_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()

    ledger = Ledger(db_path)
    alice = ledger.create_user("alice", hash_password("AlicePass123!"))
    bob = ledger.create_user("bob", hash_password("BobPass1234!"))

    ord1 = OrderInput(
        order_id="o1",
        symbol="فولاد",
        side="buy",
        quantity=10,
        price=5000,
        execute_at="2026-12-07T08:45:00+03:30",
        retry_max_attempts=4,
        retry_window_ms=2000,
        retry_interval_ms=350,
        dry_run=False,
    )
    ord2 = OrderInput(
        order_id="o2",
        symbol="فولاد",
        side="buy",
        quantity=20,
        price=5000,
        execute_at="2026-12-07T08:45:00.200+03:30",
        dry_run=False,
    )
    ledger.import_orders(alice.id, [ord1, ord2], default_max_order_value=500_000_000)
    ledger.import_orders(bob.id, [ord1], default_max_order_value=500_000_000)

    nearby = ledger.find_nearby_same_symbol_orders(
        alice.id, "فولاد", to_epoch_ms(ord2.execute_at), 350, exclude_order_key="o2"
    )
    assert [o.order_key for o in nearby] == ["o1"]

    # Atomic trigger claim succeeds once, blocks second claim, and respects kill switch
    ok, claimed, err_code = ledger.try_claim_at_trigger(alice.id, "o1")
    assert ok is True and claimed is not None and err_code is None
    assert claimed.retry_max_attempts == 4
    assert claimed.retry_interval_ms == 350

    ok2, _, err_code2 = ledger.try_claim_at_trigger(alice.id, "o1")
    assert ok2 is False and err_code2 == "not_claimable"

    ledger.set_kill_switch(alice.id, True)
    ok_kill, _, err_kill = ledger.try_claim_at_trigger(alice.id, "o2")
    assert ok_kill is False and err_kill == "kill_switch"
    assert ledger.get_order(alice.id, "o2").status == "CANCELLED"  # type: ignore[union-attr]

    # Broker clock status persists globally in app_state
    stored, wrote = ledger.set_broker_clock_status(
        BrokerClockStatus(
            offset_ms=-125.5,
            rtt_ms=42.0,
            source="http-date-edge",
            checked_at="2026-12-07T08:35:00+03:30",
            warning=None,
        )
    )
    assert wrote is True
    loaded = ledger.get_broker_clock_status()
    assert loaded == stored
    assert loaded.offset_ms == -125.5
    assert loaded.rtt_ms == 42.0
    assert loaded.source == "http-date-edge"


def test_list_orders_newest_first_and_tie_breaking(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "orders_sort.db")
    alice = ledger.create_user("alice", hash_password("AlicePass123!"))
    bob = ledger.create_user("bob", hash_password("BobPass1234!"))

    def _order(order_id: str, execute_at: str) -> OrderInput:
        return OrderInput(
            order_id=order_id,
            symbol="فولاد",
            side="buy",
            quantity=10,
            price=5000,
            execute_at=execute_at,
        )

    ledger.import_orders(
        alice.id,
        [
            _order("ord-old", "2026-12-06T08:45:00+03:30"),
            _order("ord-mid-1", "2026-12-07T08:45:00+03:30"),
            _order("ord-mid-2", "2026-12-07T08:45:00+03:30"),
            _order("ord-new", "2026-12-08T08:45:00+03:30"),
            _order("ord-earliest", "2026-12-05T08:45:00+03:30"),
        ],
        default_max_order_value=1_000_000,
    )
    ledger.import_orders(
        bob.id,
        [_order("bob-latest", "2026-12-09T08:45:00+03:30")],
        default_max_order_value=1_000_000,
    )

    assert [o.order_key for o in ledger.list_orders(user_id=alice.id)] == [
        "ord-earliest",
        "ord-old",
        "ord-mid-1",
        "ord-mid-2",
        "ord-new",
    ]
    assert [
        o.order_key for o in ledger.list_orders(user_id=alice.id, newest_first=True)
    ] == [
        "ord-new",
        "ord-mid-2",
        "ord-mid-1",
        "ord-old",
        "ord-earliest",
    ]
    assert [o.order_key for o in ledger.list_orders(newest_first=True)] == [
        "bob-latest",
        "ord-new",
        "ord-mid-2",
        "ord-mid-1",
        "ord-old",
        "ord-earliest",
    ]


def test_oms_server_time_clock_protected_against_coarse_overwrite(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "clock.db")
    fresh_ts = now_tehran().isoformat()
    oms_status = BrokerClockStatus(
        offset_ms=-45.2,
        rtt_ms=11.0,
        source="oms-server-time",
        checked_at=fresh_ts,
        warning=None,
    )
    stored, wrote = ledger.set_broker_clock_status(oms_status)
    assert wrote is True
    assert stored.source == "oms-server-time"

    coarse = BrokerClockStatus(
        offset_ms=500.0,
        rtt_ms=25.0,
        source="http-date",
        checked_at=fresh_ts,
        warning=None,
    )
    kept, wrote_coarse = ledger.set_broker_clock_status(coarse)
    assert wrote_coarse is False
    assert kept.source == "oms-server-time"
    assert kept.offset_ms == -45.2

    newer_oms = BrokerClockStatus(
        offset_ms=-40.0,
        rtt_ms=9.0,
        source="oms-server-time",
        checked_at=fresh_ts,
        warning=None,
    )
    updated, wrote_oms = ledger.set_broker_clock_status(newer_oms)
    assert wrote_oms is True
    assert updated.offset_ms == -40.0


def test_runtime_execution_settings_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "exec_settings.db"
    ledger = Ledger(db_path)
    assert ledger.get_runtime_execution_settings() == {}

    ledger.set_runtime_execution_settings(
        open_click_mode="in_page",
        compensate_broker_clock_offset=True,
    )
    reopened = Ledger(db_path)
    assert reopened.get_runtime_execution_settings() == {
        "open_click_mode": "in_page",
        "compensate_broker_clock_offset": True,
    }

    reopened.set_runtime_execution_settings(
        open_click_mode="single",
        compensate_broker_clock_offset=False,
    )
    final_ledger = Ledger(db_path)
    assert final_ledger.get_runtime_execution_settings() == {
        "open_click_mode": "single",
        "compensate_broker_clock_offset": False,
    }
    assert final_ledger.get_state("open_click_mode") == "single"
    assert final_ledger.get_state("compensate_broker_clock_offset") == "false"

    # Legacy stored 'pair' coerces to 'in_page' on read
    final_ledger.set_state("open_click_mode", "pair")
    assert final_ledger.get_runtime_execution_settings()["open_click_mode"] == "in_page"

    # open_click_lead_enabled and safety margin persist atomically when provided
    final_ledger.set_runtime_execution_settings(
        open_click_mode="in_page",
        compensate_broker_clock_offset=True,
        open_click_lead_enabled=True,
        open_click_lead_safety_margin_ms=25,
    )
    assert Ledger(db_path).get_runtime_execution_settings() == {
        "open_click_mode": "in_page",
        "compensate_broker_clock_offset": True,
        "open_click_lead_enabled": True,
        "open_click_lead_safety_margin_ms": 25,
    }

    # Switching to single mode coerces open_click_lead_enabled to False on write & read
    final_ledger.set_runtime_execution_settings(
        open_click_mode="single",
        compensate_broker_clock_offset=True,
        open_click_lead_enabled=True,
        open_click_lead_safety_margin_ms=0,
    )
    assert Ledger(db_path).get_runtime_execution_settings() == {
        "open_click_mode": "single",
        "compensate_broker_clock_offset": True,
        "open_click_lead_enabled": False,
        "open_click_lead_safety_margin_ms": 0,
    }
    final_ledger.set_state("open_click_lead_enabled", "true")
    assert Ledger(db_path).get_runtime_execution_settings()["open_click_lead_enabled"] is False

    for bad_margin in (-1, 201, True):
        with pytest.raises(ValueError, match="open_click_lead_safety_margin_ms"):
            reopened.set_runtime_execution_settings(
                open_click_mode="in_page",
                compensate_broker_clock_offset=False,
                open_click_lead_safety_margin_ms=bad_margin,
            )

    with pytest.raises(ValueError, match="open_click_mode"):
        reopened.set_runtime_execution_settings(
            open_click_mode="pair",
            compensate_broker_clock_offset=False,
        )
    with pytest.raises(ValueError, match="open_click_mode"):
        reopened.set_runtime_execution_settings(
            open_click_mode="invalid",
            compensate_broker_clock_offset=False,
        )
