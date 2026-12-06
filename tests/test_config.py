from pathlib import Path

import pytest
from pydantic import ValidationError

from lithium_easytrader.config import OrderInput, load_orders_yaml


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
