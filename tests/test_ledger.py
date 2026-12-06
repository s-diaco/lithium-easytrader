from pathlib import Path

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
    summary = ledger.import_orders([_sample_order("ord-1")], default_max_order_value=1_000_000)
    assert summary.inserted == ["ord-1"]

    # Claim once succeeds, second claim fails atomically
    assert ledger.claim_for_submission("ord-1") is True
    assert ledger.claim_for_submission("ord-1") is False

    ledger.finalize_execution("ord-1", status="SUBMITTED")
    assert ledger.get_order("ord-1").status == "SUBMITTED"

    # Re-importing same order_id must NOT overwrite SUBMITTED status
    summary2 = ledger.import_orders([_sample_order("ord-1")], default_max_order_value=1_000_000)
    assert summary2.skipped_locked == ["ord-1"]
    assert ledger.delete_order("ord-1") is False


def test_startup_recovery_moves_submitting_to_unknown(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.db")
    ledger.import_orders(
        [_sample_order("in-flight"), _sample_order("prewarmed")],
        default_max_order_value=1_000_000,
    )
    assert ledger.claim_for_submission("in-flight") is True
    assert ledger.claim_for_prewarm("prewarmed") is True

    recovered = ledger.recover_stale_in_flight_orders()
    assert len(recovered) == 2
    assert ledger.get_order("in-flight").status == "UNKNOWN"
    assert ledger.get_order("prewarmed").status == "PENDING"
