"""On-demand low-memory Playwright browser manager and storage_state handling."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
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


class BrowserManager:
    """Manages an on-demand Playwright Chromium browser to keep idle RAM near zero."""

    def __init__(
        self,
        storage_state_path: Path,
        *,
        headless: bool = True,
        executable_path: str = "",
        idle_close_seconds: int = 20,
    ) -> None:
        self.storage_state_path = storage_state_path
        self.headless = headless
        self.executable_path = executable_path.strip()
        self.idle_close_seconds = idle_close_seconds

        self._lock = asyncio.Lock()
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._leases = 0
        self._idle_task: asyncio.Task[None] | None = None

    @property
    def is_running(self) -> bool:
        return self._browser is not None and self._browser.is_connected()

    def has_storage_state(self) -> bool:
        return self.storage_state_path.exists() and self.storage_state_path.stat().st_size > 2

    async def _start_locked(self) -> BrowserContext:
        if self._idle_task is not None and not self._idle_task.done():
            self._idle_task.cancel()
            self._idle_task = None

        if self._context is not None and self._browser is not None and self._browser.is_connected():
            return self._context

        logger.info("Starting on-demand Chromium instance (headless=%s)...", self.headless)
        self._playwright = await async_playwright().start()
        launch_kwargs: dict[str, Any] = {
            "headless": self.headless,
            "args": list(LOW_MEMORY_CHROMIUM_ARGS),
        }
        if self.executable_path:
            launch_kwargs["executable_path"] = self.executable_path
        self._browser = await self._playwright.chromium.launch(**launch_kwargs)

        context_kwargs: dict[str, Any] = {
            "viewport": {"width": 1366, "height": 840},
            "locale": "fa-IR",
            "timezone_id": "Asia/Tehran",
        }
        if self.has_storage_state():
            context_kwargs["storage_state"] = str(self.storage_state_path)
        self._context = await self._browser.new_context(**context_kwargs)
        return self._context

    async def _close_locked(self) -> None:
        if self._idle_task is not None and not self._idle_task.done():
            self._idle_task.cancel()
            self._idle_task = None

        if self._context is not None:
            with suppress(Exception):
                await self._context.close()
            self._context = None

        if self._browser is not None:
            with suppress(Exception):
                await self._browser.close()
            self._browser = None

        if self._playwright is not None:
            with suppress(Exception):
                await self._playwright.stop()
            self._playwright = None

        logger.info("Closed on-demand Chromium instance to free RAM.")

    async def _idle_close_worker(self) -> None:
        try:
            await asyncio.sleep(self.idle_close_seconds)
            async with self._lock:
                if self._leases == 0 and self._browser is not None:
                    await self._close_locked()
        except asyncio.CancelledError:
            return

    async def reset_session(self) -> None:
        """Close current browser/context so updated storage_state.json is loaded on next use."""
        async with self._lock:
            if self._leases == 0:
                await self._close_locked()
            else:
                logger.warning(
                    "Browser has active leases; new storage_state will load after completion."
                )

    async def shutdown(self) -> None:
        """Force-close Playwright resources during application shutdown."""
        async with self._lock:
            self._leases = 0
            await self._close_locked()

    @asynccontextmanager
    async def page_lease(self, *, close_immediately: bool = False) -> AsyncIterator[Page]:
        """Acquire a dedicated Browser page for an operation and release cleanly afterward."""
        async with self._lock:
            ctx = await self._start_locked()
            self._leases += 1
            page = await ctx.new_page()

        try:
            yield page
        finally:
            with suppress(Exception):
                await page.close()
            async with self._lock:
                self._leases = max(0, self._leases - 1)
                if self._leases == 0:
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
