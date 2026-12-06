from pathlib import Path

import pytest
from pydantic import ValidationError

from lithium_easytrader.config import OrderInput, Settings, load_orders_yaml


def test_order_input_valid_and_cap() -> None:
    order = OrderInput(
        order_id="foolad-1",
        symbol="فولاد",
        side="buy",
        quantity=100,
        price=5000,
        execute_at="2026-12-07T08:45:00+03:30",
        max_total_value=600_000,
    )
    assert order.total_value == 500_000
    assert order.resolve_max_total_value(1_000_000) == 600_000


def test_order_input_rejects_exceeding_cap() -> None:
    with pytest.raises(ValidationError):
        OrderInput(
            order_id="too-big",
            symbol="فولاد",
            side="buy",
            quantity=1000,
            price=5000,
            execute_at="2026-12-07T08:45:00+03:30",
            max_total_value=1_000_000,
        )


def test_order_default_cap_enforced() -> None:
    order = OrderInput(
        order_id="default-cap-check",
        symbol="شستا",
        side="sell",
        quantity=10_000,
        price=5000,
        execute_at="2026-12-07T08:45:00",
    )
    with pytest.raises(ValueError):
        order.resolve_max_total_value(10_000_000)


def test_invalid_order_id_rejected() -> None:
    with pytest.raises(ValidationError):
        OrderInput(
            order_id="bad id with spaces!",
            symbol="فولاد",
            side="buy",
            quantity=10,
            price=1000,
            execute_at="2026-12-07T08:45:00+03:30",
        )


def test_load_orders_yaml_rejects_duplicate_ids(tmp_path: Path) -> None:
    yaml_file = tmp_path / "orders.yaml"
    yaml_file.write_text(
        """
orders:
  - order_id: dup-1
    symbol: فولاد
    side: buy
    quantity: 10
    price: 5000
    execute_at: "2026-12-07T08:45:00+03:30"
  - order_id: dup-1
    symbol: شستا
    side: sell
    quantity: 10
    price: 2000
    execute_at: "2026-12-07T08:45:00+03:30"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        load_orders_yaml(yaml_file)


def test_subsecond_execute_at_and_seo_300ms_retry_bounds() -> None:
    order = OrderInput(
        order_id="fast-open-1",
        symbol="فولاد",
        side="buy",
        quantity=10,
        price=5000,
        execute_at="2026-12-07T08:45:00.150+03:30",
        retry_max_attempts=5,
        retry_window_ms=2000,
        retry_interval_ms=350,
    )
    assert order.execute_at.microsecond == 150_000
    assert order.resolve_retry_policy(
        default_max_attempts=1,
        default_window_ms=0,
        default_interval_ms=350,
        min_symbol_interval_ms=350,
        max_allowed_attempts=20,
        max_allowed_window_ms=15_000,
    ) == (5, 2000, 350)

    # Intervals under 300ms violate SEO high-frequency rule and must be rejected
    with pytest.raises(ValidationError):
        OrderInput(
            order_id="too-fast-retry",
            symbol="فولاد",
            side="buy",
            quantity=10,
            price=5000,
            execute_at="2026-12-07T08:45:00+03:30",
            retry_interval_ms=250,
        )

    with pytest.raises(ValidationError):
        Settings(min_symbol_order_interval_ms=299)

    # Explicit interval below configured min_symbol_interval_ms (e.g. 320 < 350) is rejected
    order_320 = OrderInput(
        order_id="below-buffer",
        symbol="فولاد",
        side="buy",
        quantity=10,
        price=5000,
        execute_at="2026-12-07T08:45:00+03:30",
        retry_interval_ms=320,
    )
    with pytest.raises(ValueError, match="min_symbol_order_interval_ms"):
        order_320.resolve_retry_policy(
            default_max_attempts=1,
            default_window_ms=0,
            default_interval_ms=350,
            min_symbol_interval_ms=350,
            max_allowed_attempts=20,
            max_allowed_window_ms=15_000,
        )
