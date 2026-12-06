from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from lithium_easytrader.auth import hash_password
from lithium_easytrader.cli import app

runner = CliRunner()


def test_cli_user_management_and_import_orders(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    artifacts_dir = tmp_path / "artifacts"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("ARTIFACTS_DIR", str(artifacts_dir))
    monkeypatch.setenv("DASHBOARD_USERNAME", "admin")
    monkeypatch.setenv("DASHBOARD_PASSWORD_HASH", hash_password("AdminPass123!"))

    # 1. Create a regular trader user
    res_create = runner.invoke(
        app,
        [
            "create-user",
            "--username",
            "trader1",
            "--password",
            "Trader1Pass!",
            "--role",
            "user",
            "--telegram-chat-id",
            "555444",
        ],
    )
    assert res_create.exit_code == 0, res_create.output
    assert "trader1" in res_create.output

    # 2. List users shows both admin and trader1
    res_list = runner.invoke(app, ["list-users"])
    assert res_list.exit_code == 0
    assert "admin" in res_list.output
    assert "trader1" in res_list.output

    # 3. Import orders for trader1
    orders_yaml = tmp_path / "orders.yaml"
    orders_yaml.write_text(
        """
orders:
  - order_id: cli-ord-1
    symbol: فولاد
    side: buy
    quantity: 10
    price: 5000
    execute_at: "2026-12-07T08:45:00+03:30"
""",
        encoding="utf-8",
    )
    res_imp = runner.invoke(
        app, ["import-orders", "--file", str(orders_yaml), "--user", "trader1"]
    )
    assert res_imp.exit_code == 0, res_imp.output
    assert "Inserted: 1" in res_imp.output

    # 4. Status filtered by trader1 shows cli-ord-1
    res_status = runner.invoke(app, ["status", "--user", "trader1"])
    assert res_status.exit_code == 0
    assert "cli-ord-1" in res_status.output

    # 5. Disable trader1, fail disabling last admin
    res_dis = runner.invoke(app, ["set-user-status", "--username", "trader1", "--disable"])
    assert res_dis.exit_code == 0
    res_dis_admin = runner.invoke(app, ["set-user-status", "--username", "admin", "--disable"])
    assert res_dis_admin.exit_code != 0

    # 6. Update password for trader1
    res_pw = runner.invoke(
        app, ["set-password", "--username", "trader1", "--password", "NewTraderPass9!"]
    )
    assert res_pw.exit_code == 0
