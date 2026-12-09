"""On-demand low-memory Playwright browser manager and storage_state handling."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright

logger = logging.getLogger(__name__)

MAX_STORAGE_STATE_BYTES = 5 * 1024 * 1024  # 5 MB sanity limit

LOW_MEMORY_CHROMIUM_ARGS = [
    "--disable-dev-shm-usage",
    "--no-sandbox",
    "--disable-gpu",
    "--disable-background-networking",
    "--disable-default-apps",
    "--disable-extensions",
    "--disable-sync",
    "--disable-translate",
    "--disable-features=BackForwardCache,MediaRouter,OptimizationHints",
    "--disk-cache-size=33554432",
    "--media-cache-size=16777216",
    "--metrics-recording-only",
    "--mute-audio",
    "--no-first-run",
]


def validate_storage_state_bytes(raw: bytes) -> dict[str, Any]:
    """Validate uploaded Playwright storage_state.json payload without executing it."""
    if not raw or len(raw) > MAX_STORAGE_STATE_BYTES:
        raise ValueError("storage_state.json must be non-empty and under 5 MB")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Invalid JSON in storage_state.json: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ValueError("storage_state.json root must be a JSON object")
    cookies = parsed.get("cookies")
    origins = parsed.get("origins")
    if not isinstance(cookies, list) or not isinstance(origins, list):
        raise ValueError("storage_state.json must contain 'cookies' and 'origins' lists")
    return parsed


def save_storage_state_atomic(path: Path, raw: bytes) -> dict[str, Any]:
    """Validate and atomically write storage_state.json with 0600 permissions."""
    parsed = validate_storage_state_bytes(raw)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)
    return parsed


@dataclass(slots=True)
class _ContextSlot:
    context: BrowserContext
    leases: int = 0
    stale: bool = False


class BrowserManager:
    """Manages one on-demand Chromium process with isolated per-user BrowserContexts."""

    def __init__(
        self,
        storage_state_path: Path | None = None,
        *,
        headless: bool = True,
        executable_path: str = "",
        idle_close_seconds: int = 20,
        user_agent: str = "",
        proxy: dict[str, str] | None = None,
    ) -> None:
        self.default_storage_state_path = storage_state_path
        self.headless = headless
        self.executable_path = executable_path.strip()
        self.idle_close_seconds = idle_close_seconds
        self.user_agent = user_agent.strip()
        self.proxy = dict(proxy) if proxy else None

        self._lock = asyncio.Lock()
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._contexts: dict[Path, _ContextSlot] = {}
        self._ephemeral_contexts: set[BrowserContext] = set()
        self._idle_task: asyncio.Task[None] | None = None

    @property
    def is_running(self) -> bool:
        return self._browser is not None and self._browser.is_connected()

    def _resolve_state_path(self, storage_state_path: Path | None = None) -> Path:
        target = storage_state_path or self.default_storage_state_path
        if target is None:
            raise ValueError("storage_state_path is required")
        return target.resolve()

    def has_storage_state(self, storage_state_path: Path | None = None) -> bool:
        target = self._resolve_state_path(storage_state_path)
        return target.exists() and target.stat().st_size > 2

    def _total_leases_locked(self) -> int:
        return sum(slot.leases for slot in self._contexts.values()) + len(self._ephemeral_contexts)

    def _log_resources(self, reason: str) -> None:
        with suppress(Exception):
            logger.info(
                "browser_resources reason=%s headless=%s running=%s contexts=%s pages=%s leases=%s",
                reason,
                self.headless,
                self.is_running,
                len(self._contexts) + len(self._ephemeral_contexts),
                sum(len(slot.context.pages) for slot in self._contexts.values())
                + sum(len(ctx.pages) for ctx in self._ephemeral_contexts),
                self._total_leases_locked(),
            )

    def _build_context_kwargs(
        self,
        *,
        viewport: dict[str, int] | None = None,
        storage_state: str | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "viewport": viewport or {"width": 1366, "height": 840},
            "locale": "fa-IR",
            "timezone_id": "Asia/Tehran",
        }
        if self.user_agent:
            kwargs["user_agent"] = self.user_agent
        if storage_state is not None:
            kwargs["storage_state"] = storage_state
        return kwargs

    async def _ensure_browser_locked(self) -> Browser:
        if self._idle_task is not None and not self._idle_task.done():
            self._idle_task.cancel()
            self._idle_task = None

        if self._browser is not None and self._browser.is_connected():
            return self._browser

        # Clear stale handles if a previous browser disconnected unexpectedly
        await self._close_locked()

        logger.info("Starting on-demand Chromium instance (headless=%s)...", self.headless)
        self._playwright = await async_playwright().start()
        launch_kwargs: dict[str, Any] = {
            "headless": self.headless,
            "args": list(LOW_MEMORY_CHROMIUM_ARGS),
        }
        if self.executable_path:
            launch_kwargs["executable_path"] = self.executable_path
        if self.proxy:
            launch_kwargs["proxy"] = dict(self.proxy)
        try:
            self._browser = await self._playwright.chromium.launch(**launch_kwargs)
        except BaseException:
            await self._close_locked()
            raise
        return self._browser

    async def _get_context_locked(self, state_path: Path) -> _ContextSlot:
        browser = await self._ensure_browser_locked()
        existing = self._contexts.get(state_path)
        if existing is not None:
            return existing

        storage_arg = (
            str(state_path) if state_path.exists() and state_path.stat().st_size > 2 else None
        )
        ctx = await browser.new_context(**self._build_context_kwargs(storage_state=storage_arg))
        slot = _ContextSlot(context=ctx)
        self._contexts[state_path] = slot
        return slot

    async def _close_context_locked(self, state_path: Path) -> None:
        slot = self._contexts.pop(state_path, None)
        if slot is not None:
            with suppress(Exception):
                await slot.context.close()

    async def _close_locked(self) -> None:
        idle_task, self._idle_task = self._idle_task, None
        if idle_task is not None and idle_task is not asyncio.current_task():
            idle_task.cancel()

        had_resources = bool(
            self._contexts
            or self._ephemeral_contexts
            or self._browser is not None
            or self._playwright is not None
        )

        for state_path in list(self._contexts):
            await self._close_context_locked(state_path)

        for ctx in list(self._ephemeral_contexts):
            with suppress(Exception):
                await ctx.close()
        self._ephemeral_contexts.clear()

        if self._browser is not None:
            with suppress(Exception):
                await self._browser.close()
            self._browser = None

        if self._playwright is not None:
            with suppress(Exception):
                await self._playwright.stop()
            self._playwright = None
            await asyncio.sleep(0)

        if had_resources:
            logger.info("Closed on-demand Chromium instance to free RAM.")

    async def persist_storage_state(self, storage_state_path: Path | None = None) -> bool:
        """Persist refreshed cookies/localStorage from an active, non-stale context to disk."""
        target = self._resolve_state_path(storage_state_path)
        async with self._lock:
            slot = self._contexts.get(target)
            if slot is None or slot.stale or not target.exists():
                return False
            try:
                state_dict = await slot.context.storage_state()
                raw = json.dumps(state_dict, ensure_ascii=False).encode("utf-8")
                save_storage_state_atomic(target, raw)
                return True
            except Exception as exc:
                logger.warning("Failed persisting refreshed storage_state %s: %s", target.name, exc)
                return False

    async def _idle_close_worker(self) -> None:
        try:
            await asyncio.sleep(self.idle_close_seconds)
            async with self._lock:
                if self._total_leases_locked() == 0 and self._browser is not None:
                    await self._close_locked()
        except asyncio.CancelledError:
            return

    async def reset_session(self, storage_state_path: Path | None = None) -> None:
        """Close a user's BrowserContext (or all if unspecified) so new state loads next."""
        target = storage_state_path.resolve() if storage_state_path is not None else None
        async with self._lock:
            if target is None:
                if self._total_leases_locked() == 0:
                    await self._close_locked()
                else:
                    for slot in self._contexts.values():
                        slot.stale = True
                    logger.warning(
                        "Browser has active leases; contexts marked stale for reload after exit."
                    )
                return

            slot = self._contexts.get(target)
            if slot is None:
                return
            if slot.leases == 0:
                await self._close_context_locked(target)
                if self._total_leases_locked() == 0:
                    await self._close_locked()
            else:
                slot.stale = True
                logger.warning(
                    "Session %s has active leases; new storage_state will load after exit.",
                    target.name,
                )

    async def shutdown(self) -> None:
        """Force-close Playwright resources during application shutdown."""
        async with self._lock:
            for slot in self._contexts.values():
                slot.leases = 0
            await self._close_locked()

    @asynccontextmanager
    async def page_lease(
        self,
        storage_state_path: Path | None = None,
        *,
        close_immediately: bool = False,
    ) -> AsyncIterator[Page]:
        """Acquire a dedicated Page inside the user's isolated BrowserContext."""
        state_path = self._resolve_state_path(storage_state_path)
        async with self._lock:
            slot = None
            try:
                slot = await self._get_context_locked(state_path)
                page = await slot.context.new_page()
                slot.leases += 1
                self._log_resources("page_acquired")
            except BaseException:
                if slot is not None and slot.leases == 0:
                    await self._close_context_locked(state_path)
                if self._total_leases_locked() == 0:
                    await self._close_locked()
                raise

        try:
            yield page
        finally:
            with suppress(Exception):
                await page.close()
            async with self._lock:
                cur_slot = self._contexts.get(state_path)
                if cur_slot is not None:
                    cur_slot.leases = max(0, cur_slot.leases - 1)
                    if cur_slot.leases == 0 and (close_immediately or cur_slot.stale):
                        await self._close_context_locked(state_path)

                self._log_resources("page_released")
                if self._total_leases_locked() == 0:
                    if close_immediately:
                        await self._close_locked()
                    else:
                        if self._idle_task is not None and not self._idle_task.done():
                            self._idle_task.cancel()
                        self._idle_task = asyncio.create_task(self._idle_close_worker())

    @asynccontextmanager
    async def ephemeral_page_lease(
        self,
        *,
        viewport: dict[str, int] | None = None,
        close_immediately: bool = False,
    ) -> AsyncIterator[tuple[BrowserContext, Page]]:
        """Acquire a clean isolated BrowserContext and Page (no pre-loaded storage_state)."""
        async with self._lock:
            ctx = None
            try:
                browser = await self._ensure_browser_locked()
                ctx = await browser.new_context(**self._build_context_kwargs(viewport=viewport))
                self._ephemeral_contexts.add(ctx)
                page = await ctx.new_page()
                self._log_resources("ephemeral_acquired")
            except BaseException:
                if ctx is not None:
                    self._ephemeral_contexts.discard(ctx)
                    with suppress(Exception):
                        await ctx.close()
                if self._total_leases_locked() == 0:
                    await self._close_locked()
                raise

        try:
            yield ctx, page
        finally:
            with suppress(Exception):
                await page.close()
            with suppress(Exception):
                await ctx.close()
            async with self._lock:
                self._ephemeral_contexts.discard(ctx)
                self._log_resources("page_released")
                if self._total_leases_locked() == 0:
                    if close_immediately:
                        await self._close_locked()
                    else:
                        if self._idle_task is not None and not self._idle_task.done():
                            self._idle_task.cancel()
                        self._idle_task = asyncio.create_task(self._idle_close_worker())


async def interactive_login_and_save(
    base_url: str,
    storage_state_path: Path,
    *,
    executable_path: str = "",
    timeout_seconds: int = 300,
) -> Path:
    """Launch headful Chromium for manual login (CAPTCHA/OTP) and save storage_state.json."""
    storage_state_path.parent.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as pw:
        launch_kwargs: dict[str, Any] = {
            "headless": False,
            "args": ["--disable-dev-shm-usage"],
        }
        if executable_path.strip():
            launch_kwargs["executable_path"] = executable_path.strip()
        browser = await pw.chromium.launch(**launch_kwargs)
        context = await browser.new_context(
            viewport={"width": 1366, "height": 840},
            locale="fa-IR",
            timezone_id="Asia/Tehran",
        )
        page = await context.new_page()
        await page.goto(base_url, wait_until="domcontentloaded")
        print(
            "\nComplete login manually in the opened Chromium window "
            f"(up to {timeout_seconds}s). Return here and press ENTER once logged in..."
        )
        loop = asyncio.get_running_loop()
        await asyncio.wait_for(loop.run_in_executor(None, input), timeout=timeout_seconds)
        raw_state = json.dumps(await context.storage_state(), ensure_ascii=False).encode("utf-8")
        save_storage_state_atomic(storage_state_path, raw_state)
        await browser.close()
    return storage_state_path
