"""Command-line interface sharing core services with the Web Dashboard."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict
from pathlib import Path
from typing import Annotated

import typer
import uvicorn

from .adapter import EasyTraderAdapter
from .auth import hash_password
from .browser import BrowserManager, interactive_login_and_save
from .config import Settings, load_orders_yaml, load_selectors
from .ledger import Ledger, UserRecord, UserRole
from .timeutil import check_clock_sync, measure_broker_clock_offset
from .web.app import create_app

app = typer.Typer(
    name="lithium-easytrader",
    help="Multi-tenant low-memory scheduled order executor and dashboard for d.easytrader.ir",
    no_args_is_help=True,
)


def _configure_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


def _open_ledger(settings: Settings) -> Ledger:
    settings.ensure_directories()
    ledger = Ledger(settings.db_path)
    ledger.bootstrap_env_admin(
        settings.dashboard_username,
        settings.dashboard_password_hash,
        settings.dashboard_password,
    )
    return ledger


def _resolve_user(ledger: Ledger, settings: Settings, username: str) -> UserRecord:
    target = username.strip() or settings.dashboard_username
    user = ledger.get_user_by_username(target)
    if user is None:
        typer.echo(
            f"User {target!r} not found. Create them first via 'lithium-easytrader create-user' "
            "or the Admin panel.",
            err=True,
        )
        raise typer.Exit(code=1)
    return user


@app.command("hash-password")
def cmd_hash_password(
    password: str = typer.Option(
        "",
        "--password",
        help="Plaintext password to hash (omit to enter interactively without echoing).",
    ),
) -> None:
    """Generate a portable scrypt password hash for DASHBOARD_PASSWORD_HASH."""
    pw = password or typer.prompt(
        "Dashboard password", hide_input=True, confirmation_prompt=True
    )
    typer.echo(hash_password(pw))


@app.command("create-user")
def cmd_create_user(
    username: str = typer.Option(..., "--username", "-u", help="Dashboard username (2-32 chars)"),
    password: str = typer.Option(
        "",
        "--password",
        help="Initial password (omit to prompt securely without echoing).",
    ),
    role: str = typer.Option("user", "--role", help="Account role: 'user' or 'admin'"),
    telegram_chat_id: str = typer.Option(
        "", "--telegram-chat-id", help="Optional personal Telegram chat ID or @channel"
    ),
    disabled: bool = typer.Option(False, "--disabled", help="Create user in disabled state"),
) -> None:
    """Create a new dashboard user with isolated orders and EasyTrader session."""
    if role not in ("admin", "user"):
        typer.echo("Error: --role must be 'user' or 'admin'.", err=True)
        raise typer.Exit(code=1)
    chosen_role: UserRole = "admin" if role == "admin" else "user"
    pw = password or typer.prompt("User password", hide_input=True, confirmation_prompt=True)
    settings = Settings()
    ledger = _open_ledger(settings)
    try:
        user = ledger.create_user(
            username,
            hash_password(pw),
            role=chosen_role,
            enabled=not disabled,
            telegram_chat_id=telegram_chat_id,
        )
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    ledger.add_audit_log(
        "cli_user_created",
        user_id=user.id,
        details={"username": user.username, "role": user.role},
    )
    typer.echo(f"Created user id={user.id} username={user.username!r} role={user.role}")


@app.command("list-users")
def cmd_list_users() -> None:
    """List all registered multi-tenant dashboard users."""
    settings = Settings()
    ledger = _open_ledger(settings)
    users = ledger.list_users()
    if not users:
        typer.echo("No users configured.")
        return
    counts = ledger.get_user_order_counts()
    for u in users:
        has_file = settings.user_storage_state_path(u.id).exists()
        typer.echo(
            f"id={u.id:<3} user={u.username:<18} role={u.role:<5} "
            f"enabled={str(u.enabled):<5} kill={str(u.kill_switch):<5} "
            f"session={u.session_status} (file={'yes' if has_file else 'no'}) "
            f"orders={counts.get(u.id, 0)} tg={u.telegram_chat_id or '-'}"
        )


@app.command("set-password")
def cmd_set_password(
    username: str = typer.Option(..., "--username", "-u"),
    password: str = typer.Option("", "--password"),
) -> None:
    """Reset a user's dashboard password."""
    settings = Settings()
    ledger = _open_ledger(settings)
    user = _resolve_user(ledger, settings, username)
    pw = password or typer.prompt("New password", hide_input=True, confirmation_prompt=True)
    try:
        pw_hash = hash_password(pw)
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    ledger.update_user_password(user.id, pw_hash)
    ledger.add_audit_log("cli_password_reset", user_id=user.id)
    typer.echo(f"Password updated for {user.username!r}.")


@app.command("set-user-status")
def cmd_set_user_status(
    username: str = typer.Option(..., "--username", "-u"),
    enabled: bool = typer.Option(..., "--enable/--disable"),
) -> None:
    """Enable or disable a user account."""
    settings = Settings()
    ledger = _open_ledger(settings)
    user = _resolve_user(ledger, settings, username)
    if not enabled and user.is_admin and ledger.count_enabled_admins() <= 1:
        typer.echo("Error: cannot disable the last active admin account.", err=True)
        raise typer.Exit(code=1)
    ledger.set_user_enabled(user.id, enabled)
    ledger.add_audit_log(
        "cli_user_status_changed", user_id=user.id, details={"enabled": enabled}
    )
    typer.echo(f"User {user.username!r} {'enabled' if enabled else 'disabled'}.")


@app.command("login")
def cmd_login(
    username: str = typer.Option(
        "",
        "--user",
        "-u",
        help="Optional local DB username to save directly into that user's session path.",
    ),
    out: Annotated[
        Path | None,
        typer.Option(
            "--out",
            "-o",
            help="Custom output path for storage_state.json (defaults to data/storage_state.json).",
        ),
    ] = None,
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Open headful Chromium for manual EasyTrader login and save storage_state.json."""
    _configure_logging(verbose)
    settings = Settings()
    settings.ensure_directories()
    target_path = out or settings.storage_state_path
    if username.strip() and out is None:
        ledger = _open_ledger(settings)
        user = _resolve_user(ledger, settings, username)
        target_path = settings.user_storage_state_path(user.id)

    saved = asyncio.run(
        interactive_login_and_save(
            settings.broker_base_url,
            target_path,
            executable_path=settings.playwright_chromium_executable_path,
        )
    )
    typer.echo(f"Saved session state securely (0600) to: {saved}")


@app.command("import-orders")
def cmd_import_orders(
    file: Annotated[Path, typer.Option("--file", "-f", exists=True, readable=True)],
    username: str = typer.Option("", "--user", "-u", help="Owner username (defaults to admin)"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Validate an orders YAML file and upsert into a user's SQLite ledger."""
    _configure_logging(verbose)
    settings = Settings()
    ledger = _open_ledger(settings)
    user = _resolve_user(ledger, settings, username)
    orders_file = load_orders_yaml(file)
    summary = ledger.import_orders(
        user.id,
        orders_file.orders,
        default_max_order_value=settings.default_max_order_value,
    )
    typer.echo(
        f"[{user.username}] Inserted: {len(summary.inserted)} | Updated: {len(summary.updated)} | "
        f"Skipped (locked): {len(summary.skipped_locked)}"
    )
    if summary.skipped_locked:
        typer.echo(f"Skipped locked order_ids: {', '.join(summary.skipped_locked)}")


@app.command("status")
def cmd_status(
    username: str = typer.Option("", "--user", "-u", help="Optional username filter"),
) -> None:
    """Display clock sync, user sessions, kill switches, and ledger orders."""
    settings = Settings()
    ledger = _open_ledger(settings)
    clock = check_clock_sync(settings.max_clock_drift_ms)
    typer.echo(f"Clock sync: {clock.synchronized} (source={clock.source}, warn={clock.warning})")
    typer.echo(f"FORCE_DRY_RUN={settings.force_dry_run}")

    users = (
        [_resolve_user(ledger, settings, username)]
        if username.strip()
        else ledger.list_users()
    )
    if not users:
        typer.echo("Users:      (none configured)")
        return

    for u in users:
        has_file = settings.user_storage_state_path(u.id).exists()
        typer.echo(
            f"\nUser {u.username} (id={u.id}, role={u.role}, enabled={u.enabled}): "
            f"KillSwitch={'ACTIVE' if u.kill_switch else 'DISARMED'} | "
            f"Session={u.session_status} (file={'yes' if has_file else 'no'}) — {u.session_detail}"
        )
        orders = ledger.list_orders(user_id=u.id)
        if not orders:
            typer.echo("  Orders: (none)")
            continue
        for o in orders:
            typer.echo(
                f"  - {o.order_key}: {o.side.upper()} {o.quantity}x {o.symbol} @ {o.price} "
                f"| at={o.execute_at} | status={o.status} | dry_run={o.dry_run} "
                f"| enabled={o.enabled}"
            )


@app.command("check-session")
def cmd_check_session(
    username: str = typer.Option("", "--user", "-u", help="Username whose session to verify"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Check whether a user's storage_state.json is still authenticated on EasyTrader."""
    _configure_logging(verbose)
    settings = Settings()
    ledger = _open_ledger(settings)
    user = _resolve_user(ledger, settings, username)
    state_path = settings.user_storage_state_path(user.id)
    selectors = load_selectors(settings.selectors_file)
    browser = BrowserManager(
        state_path,
        headless=settings.playwright_headless,
        executable_path=settings.playwright_chromium_executable_path,
    )
    adapter = EasyTraderAdapter(selectors, settings.artifacts_dir)

    async def _run() -> bool:
        if not browser.has_storage_state(state_path):
            ledger.set_session_health(user.id, "missing", "storage_state.json missing")
            typer.echo(
                f"Session missing for {user.username!r}: run 'lithium-easytrader login' "
                "and upload it in the dashboard."
            )
            return False
        try:
            async with browser.page_lease(
                storage_state_path=state_path, close_immediately=True
            ) as page:
                res = await adapter.check_session(page)
            ledger.set_session_health(
                user.id, res.status, res.detail, account=res.account or None
            )
            typer.echo(
                f"[{user.username}] Session {res.status}: {res.detail} (url={res.url})"
            )
            return res.authenticated
        finally:
            await browser.shutdown()

    ok = asyncio.run(_run())
    if not ok:
        raise typer.Exit(code=1)


@app.command("verify-selectors")
def cmd_verify_selectors(
    username: str = typer.Option("", "--user", "-u", help="Username whose session to test"),
    symbol: str = typer.Option(
        "",
        "--symbol",
        "-s",
        help="Optional symbol for result-item template check",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Verify configured selectors.yaml locators against a live authenticated EasyTrader page."""
    _configure_logging(verbose)
    settings = Settings()
    ledger = _open_ledger(settings)
    user = _resolve_user(ledger, settings, username)
    state_path = settings.user_storage_state_path(user.id)
    if not state_path.exists() and settings.storage_state_path.exists():
        state_path = settings.storage_state_path
    selectors = load_selectors(settings.selectors_file)
    browser = BrowserManager(
        state_path,
        headless=settings.playwright_headless,
        executable_path=settings.playwright_chromium_executable_path,
    )
    adapter = EasyTraderAdapter(selectors, settings.artifacts_dir)

    async def _run() -> None:
        if not browser.has_storage_state(state_path):
            typer.echo("storage_state.json missing; run 'login' first.")
            raise typer.Exit(code=1)
        try:
            async with browser.page_lease(
                storage_state_path=state_path, close_immediately=True
            ) as page:
                probes = await adapter.inspect_selectors(page, symbol=symbol.strip() or None)
            for p in probes:
                mark = "OK  " if p.count > 0 else "MISS"
                typer.echo(
                    f"[{mark}] {p.group:<28} count={p.count:<3} selector={p.matched_selector}"
                )
        finally:
            await browser.shutdown()

    asyncio.run(_run())


@app.command("broker-orders")
def cmd_broker_orders(
    username: str = typer.Option("", "--user", "-u", help="Username whose session to inspect"),
    symbol: str = typer.Option("", "--symbol", "-s", help="Optional symbol filter"),
    queue: bool = typer.Option(
        True,
        "--queue/--no-queue",
        help="Also fetch per-order queue position and volume ahead (read-only).",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print sanitized snapshot as JSON."),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Read-only check of active EasyTrader orders, registration time, and queue position."""
    _configure_logging(verbose)
    settings = Settings()
    ledger = _open_ledger(settings)
    user = _resolve_user(ledger, settings, username)
    state_path = settings.user_storage_state_path(user.id)
    selectors = load_selectors(settings.selectors_file)
    browser = BrowserManager(
        state_path,
        headless=settings.playwright_headless,
        executable_path=settings.playwright_chromium_executable_path,
    )
    adapter = EasyTraderAdapter(selectors, settings.artifacts_dir)

    async def _run() -> bool:
        if not browser.has_storage_state(state_path):
            typer.echo(
                f"Session missing for {user.username!r}: run 'lithium-easytrader login' "
                "and upload it in the dashboard.",
                err=True,
            )
            return False
        try:
            async with browser.page_lease(
                storage_state_path=state_path, close_immediately=True
            ) as page:
                snapshot = await adapter.fetch_broker_orders(
                    page, symbol=symbol.strip() or None, include_queue=queue
                )
        finally:
            await browser.shutdown()

        if as_json:
            typer.echo(json.dumps(asdict(snapshot), ensure_ascii=False, indent=2))
            return snapshot.authenticated

        if not snapshot.authenticated:
            typer.echo(
                f"[{user.username}] Session invalid: {snapshot.detail}",
                err=True,
            )
            return False

        if not snapshot.orders:
            typer.echo(f"[{user.username}] {snapshot.detail or 'No open orders found.'}")
            return True

        typer.echo(f"[{user.username}] {snapshot.detail} (checked_at={snapshot.checked_at})")
        for o in snapshot.orders:
            sym_display = o.symbol or "—"
            queue_str = ""
            if o.queue_place is not None:
                ahead_str = f" (ahead: {o.volume_ahead:,})" if o.volume_ahead is not None else ""
                queue_str = f" | queue=#{o.queue_place:,}{ahead_str}"
            typer.echo(
                f"  - {sym_display}: {o.side.upper()} {o.quantity:,} "
                f"(filled: {o.executed_quantity:,}) @ {o.price:,} | "
                f"state={o.order_state or '-'} | registered={o.created_at or '-'}{queue_str}"
            )
        return True

    ok = asyncio.run(_run())
    if not ok:
        raise typer.Exit(code=1)


@app.command("check-clock")
def cmd_check_clock(
    precise: bool = typer.Option(
        True,
        "--precise/--fast",
        help="Wait for an HTTP Date second transition for sub-second calibration.",
    ),
) -> None:
    """Measure host NTP sync and d.easytrader.ir HTTP Date clock offset."""
    settings = Settings()
    ntp = check_clock_sync(settings.max_clock_drift_ms)
    typer.echo(
        f"Host NTP:     sync={ntp.synchronized} source={ntp.source} "
        f"offset_ms={ntp.offset_ms} warn={ntp.warning}"
    )
    st_cfg = settings.broker_server_time_url.strip()
    broker = asyncio.run(
        measure_broker_clock_offset(
            settings.broker_base_url,
            sample_second_edge=precise,
            server_time_url=st_cfg or None,
        )
    )
    typer.echo(
        f"Broker Clock: source={broker.source} offset_ms={broker.offset_ms} "
        f"rtt_ms={broker.rtt_ms} warn={broker.warning}"
    )


@app.command("serve")
def cmd_serve(
    host: str = typer.Option("", "--host", help="Bind host (defaults to APP_HOST env)"),
    port: int = typer.Option(0, "--port", help="Bind port (defaults to APP_PORT env)"),
    no_scheduler: bool = typer.Option(False, "--no-scheduler", help="Disable background scheduler"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Start the FastAPI dashboard and single-process precision scheduler."""
    _configure_logging(verbose)
    settings = Settings()
    web_app = create_app(settings, start_scheduler=not no_scheduler)
    uvicorn.run(
        web_app,
        host=host or settings.app_host,
        port=port or settings.app_port,
        workers=1,
        log_level="debug" if verbose else "info",
    )


def main() -> None:
    app()


if __name__ == "__main__":
    main()
