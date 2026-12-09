"""In-dashboard interactive EasyTrader login via WebSocket + Playwright CDP screencast."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import secrets
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlparse

from fastapi import WebSocket, WebSocketDisconnect
from playwright.async_api import BrowserContext, CDPSession, Page

from .adapter import EasyTraderAdapter, is_auth_callback_url, is_login_redirect_url
from .browser import BrowserManager, save_storage_state_atomic
from .config import Settings
from .ledger import Ledger, UserRecord
from .scheduler import OrderScheduler

logger = logging.getLogger(__name__)

INTERACTIVE_VIEWPORT = {"width": 1280, "height": 800}
RESERVATION_TTL_SECONDS = 25.0
MAX_WS_TEXT_BYTES = 8192
MAX_TEXT_INPUT_CHARS = 512
MONITOR_POLL_SECONDS = 0.75

ALLOWED_MOUSE_BUTTONS: frozenset[str] = frozenset({"left", "right", "middle"})
ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "Enter",
        "Backspace",
        "Tab",
        "Delete",
        "ArrowLeft",
        "ArrowRight",
        "ArrowUp",
        "ArrowDown",
        "Home",
        "End",
        "PageUp",
        "PageDown",
        "Space",
        " ",
    }
)


class InteractiveLoginConflictError(Exception):
    """Raised when an interactive login slot cannot be reserved right now."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class InteractiveSessionTicket:
    """Short-lived single-use ticket returned to the dashboard client."""

    session_id: str
    ticket: str
    user_id: int
    username: str
    timeout_seconds: int
    idle_seconds: int


@dataclass
class _ActiveSession:
    session_id: str
    ticket: str
    user_id: int
    username: str
    reserved_at_mono: float
    connected: bool = False
    started_at_mono: float = 0.0
    last_activity_mono: float = 0.0
    closed_event: asyncio.Event = field(default_factory=asyncio.Event)
    close_reason: str | None = None
    done: bool = False
    saving: bool = False
    auth_confirm_hits: int = 0
    frame_queue: asyncio.Queue[bytes] = field(default_factory=lambda: asyncio.Queue(maxsize=1))
    active_page: Page | None = None
    cdp: CDPSession | None = None
    ws_send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    websocket: WebSocket | None = None
    expiry_task: asyncio.Task[None] | None = None
    runner_task: asyncio.Task[None] | None = None
    last_status_state: str = ""
    frame_tasks: set[asyncio.Task] = field(default_factory=set)
    cdp_frame_callback: Callable | None = None

    def enqueue_frame(self, jpg_bytes: bytes) -> None:
        if self.frame_queue.full():
            with suppress(asyncio.QueueEmpty):
                self.frame_queue.get_nowait()
        with suppress(asyncio.QueueFull):
            self.frame_queue.put_nowait(jpg_bytes)


def _clamp(value: Any, low: float, high: float, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if num != num:  # NaN check
        return default
    return max(low, min(high, num))


def _sanitize_url_for_client(url: str) -> str:
    """Return scheme + host + path without OIDC query parameters or fragments."""
    try:
        parsed = urlparse(url)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path or '/'}"
    except Exception:
        pass
    return ""


class InteractiveLoginManager:
    """Manages singleton server-side interactive EasyTrader login sessions."""

    def __init__(
        self,
        settings: Settings,
        ledger: Ledger,
        browser: BrowserManager,
        adapter: EasyTraderAdapter,
        scheduler: OrderScheduler,
    ) -> None:
        self.settings = settings
        self.ledger = ledger
        self.browser = browser
        self.adapter = adapter
        self.scheduler = scheduler
        self._lock = asyncio.Lock()
        self._active: _ActiveSession | None = None

    @property
    def has_active_session(self) -> bool:
        return self._active is not None and not self._active.done

    async def _expire_reservation_later(self, session: _ActiveSession) -> None:
        try:
            await asyncio.sleep(RESERVATION_TTL_SECONDS)
            async with self._lock:
                if self._active is session and not session.connected and not session.done:
                    session.done = True
                    session.close_reason = "reservation_expired"
                    session.closed_event.set()
                    self._active = None
        except asyncio.CancelledError:
            return

    async def _abort_session(self, session: _ActiveSession, reason: str) -> None:
        if not session.done:
            session.close_reason = reason
            session.closed_event.set()
        if session.expiry_task is not None and not session.expiry_task.done():
            session.expiry_task.cancel()
        runner = session.runner_task
        if runner is None:
            session.done = True
        elif not runner.done():
            with suppress(asyncio.TimeoutError, asyncio.CancelledError, Exception):
                await asyncio.wait_for(asyncio.shield(runner), timeout=3.0)

    async def reserve_session(self, user: UserRecord) -> InteractiveSessionTicket:
        """Reserve the global interactive login slot for the given user."""
        if self.scheduler.has_imminent_or_active_order():
            raise InteractiveLoginConflictError(
                "scheduler_busy",
                "A scheduled order is active or entering pre-warm; try again shortly.",
            )

        existing_to_abort: _ActiveSession | None = None
        async with self._lock:
            now = time.monotonic()
            cur = self._active
            if cur is not None:
                if not cur.connected and (now - cur.reserved_at_mono) > RESERVATION_TTL_SECONDS:
                    cur.done = True
                    cur.close_reason = "reservation_expired"
                    cur.closed_event.set()
                    self._active = None
                elif cur.user_id != user.id and not cur.done:
                    raise InteractiveLoginConflictError(
                        "already_active_other",
                        "Another user is currently logging into EasyTrader; please wait.",
                    )
                else:
                    existing_to_abort = cur

        if existing_to_abort is not None:
            await self._abort_session(existing_to_abort, "replaced")
            async with self._lock:
                if self._active is existing_to_abort:
                    self._active = None

        async with self._lock:
            if self.scheduler.has_imminent_or_active_order():
                raise InteractiveLoginConflictError(
                    "scheduler_busy",
                    "A scheduled order is active or entering pre-warm; try again shortly.",
                )
            cur = self._active
            if cur is not None and not cur.done and cur.user_id != user.id:
                raise InteractiveLoginConflictError(
                    "already_active_other",
                    "Another user is currently logging into EasyTrader; please wait.",
                )

            now = time.monotonic()
            session = _ActiveSession(
                session_id=secrets.token_urlsafe(18),
                ticket=secrets.token_urlsafe(24),
                user_id=user.id,
                username=user.username,
                reserved_at_mono=now,
            )
            session.expiry_task = asyncio.create_task(
                self._expire_reservation_later(session),
                name=f"login-reserve-expire-{session.session_id[:8]}",
            )
            self._active = session
            return InteractiveSessionTicket(
                session_id=session.session_id,
                ticket=session.ticket,
                user_id=user.id,
                username=user.username,
                timeout_seconds=self.settings.interactive_login_timeout_seconds,
                idle_seconds=self.settings.interactive_login_idle_seconds,
            )

    async def claim_ws_session(
        self, session_id: str, ticket: str, user_id: int
    ) -> _ActiveSession | None:
        """Validate and consume a single-use WebSocket login ticket."""
        async with self._lock:
            cur = self._active
            if cur is None or cur.done or cur.connected:
                return None
            if cur.user_id != user_id:
                return None
            if not hmac.compare_digest(cur.session_id, session_id):
                return None
            if not hmac.compare_digest(cur.ticket, ticket):
                return None
            if (time.monotonic() - cur.reserved_at_mono) > RESERVATION_TTL_SECONDS:
                cur.done = True
                cur.close_reason = "reservation_expired"
                cur.closed_event.set()
                self._active = None
                return None
            if cur.expiry_task is not None and not cur.expiry_task.done():
                cur.expiry_task.cancel()
            now = time.monotonic()
            cur.connected = True
            cur.started_at_mono = now
            cur.last_activity_mono = now
            return cur

    async def cancel_user_session(self, user_id: int) -> bool:
        """Cancel an active or reserved interactive login belonging to user_id."""
        async with self._lock:
            cur = self._active
            if cur is None or cur.user_id != user_id or cur.done:
                return False
        await self._abort_session(cur, "cancelled")
        async with self._lock:
            if self._active is cur:
                self._active = None
        return True

    async def yield_for_order(self) -> None:
        """Preempt any active interactive login before scheduled order pre-warm."""
        async with self._lock:
            cur = self._active
            if cur is None or cur.done:
                return
        logger.warning(
            "Preempting interactive login session for user_id=%s due to imminent order pre-warm.",
            cur.user_id,
        )
        await self._abort_session(cur, "preempted")
        self.ledger.add_audit_log(
            "interactive_login_preempted",
            user_id=cur.user_id,
            level="WARNING",
            details={"reason": "order_prewarm_imminent"},
        )
        async with self._lock:
            if self._active is cur:
                self._active = None

    async def shutdown(self) -> None:
        """Cancel any active interactive login during application shutdown."""
        async with self._lock:
            cur = self._active
        if cur is not None:
            await self._abort_session(cur, "shutdown")
        async with self._lock:
            self._active = None

    async def _send_json(self, session: _ActiveSession, payload: dict[str, Any]) -> None:
        ws = session.websocket
        if ws is None:
            return
        async with session.ws_send_lock:
            with suppress(Exception):
                await ws.send_json(payload)

    async def _send_bytes(self, session: _ActiveSession, data: bytes) -> None:
        ws = session.websocket
        if ws is None:
            return
        async with session.ws_send_lock:
            with suppress(Exception):
                await ws.send_bytes(data)

    async def _stop_cdp(self, session: _ActiveSession) -> None:
        cdp = session.cdp
        session.cdp = None
        callback, session.cdp_frame_callback = session.cdp_frame_callback, None
        tasks = list(session.frame_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        session.frame_tasks.clear()
        if cdp is not None:
            if callback is not None:
                with suppress(Exception):
                    cdp.remove_listener("Page.screencastFrame", callback)
            with suppress(Exception):
                await cdp.send("Page.stopScreencast")
            with suppress(Exception):
                await cdp.detach()

    async def _attach_page(
        self, context: BrowserContext, page: Page, session: _ActiveSession
    ) -> Callable[[], Any] | None:
        """Attach CDP screencast to page (or fallback screenshot callback if unavailable)."""
        await self._stop_cdp(session)
        session.active_page = page

        try:
            cdp = await context.new_cdp_session(page)
        except Exception:
            # Non-Chromium test doubles without CDP fall back to polling page.screenshot
            async def _poll_shot() -> None:
                if session.done or session.active_page is not page:
                    return
                with suppress(Exception):
                    raw = await page.screenshot(type="jpeg", quality=70, full_page=False)
                    if raw:
                        session.enqueue_frame(raw)

            return _poll_shot

        session.cdp = cdp

        def _on_frame(event: dict[str, Any]) -> None:
            if session.done or session.cdp is not cdp:
                return
            frame_sid = event.get("sessionId")
            data_b64 = event.get("data", "")

            async def _ack_and_queue() -> None:
                if frame_sid is not None:
                    with suppress(Exception):
                        await cdp.send("Page.screencastFrameAck", {"sessionId": frame_sid})
                if data_b64:
                    with suppress(Exception):
                        session.enqueue_frame(base64.b64decode(data_b64))

            task = asyncio.create_task(_ack_and_queue())
            session.frame_tasks.add(task)
            task.add_done_callback(session.frame_tasks.discard)

        session.cdp_frame_callback = _on_frame
        cdp.on("Page.screencastFrame", _on_frame)
        await cdp.send(
            "Page.startScreencast",
            {
                "format": "jpeg",
                "quality": self.settings.interactive_login_jpeg_quality,
                "maxWidth": INTERACTIVE_VIEWPORT["width"],
                "maxHeight": INTERACTIVE_VIEWPORT["height"],
                "everyNthFrame": 1,
            },
        )
        return None

    def _is_on_broker_host(self, url: str) -> bool:
        try:
            broker_host = (urlparse(self.settings.broker_base_url).hostname or "").lower()
            cur_host = (urlparse(url).hostname or "").lower()
            return bool(broker_host and cur_host and cur_host == broker_host)
        except Exception:
            return False

    async def _classify_page_state(
        self, page: Page
    ) -> tuple[Literal["loading", "auth_callback", "login_page", "authenticated"], str | None]:
        url = page.url or ""
        if not url or url == "about:blank":
            return "loading", None
        if is_auth_callback_url(url):
            return "auth_callback", None
        if is_login_redirect_url(url):
            return "login_page", None
        if await self.adapter._any_visible_now(page, self.adapter.selectors.login_indicators):
            return "login_page", None
        if self._is_on_broker_host(url):
            auth_sel = await self.adapter._any_visible_now(
                page, self.adapter.selectors.authenticated_indicators
            )
            if auth_sel:
                return "authenticated", auth_sel
        return "loading", None

    async def _persist_and_finish(
        self,
        context: BrowserContext,
        page: Page,
        session: _ActiveSession,
        *,
        mode: Literal["auto", "manual"],
    ) -> bool:
        if session.saving or session.done:
            return False
        session.saving = True
        try:
            state, auth_sel = await self._classify_page_state(page)
            if mode == "manual" and (
                state in ("login_page", "auth_callback")
                or not self._is_on_broker_host(page.url or "")
            ):
                await self._send_json(
                    session,
                    {"type": "warning", "code": "still_on_login"},
                )
                return False

            await self._send_json(session, {"type": "status", "state": "saving"})
            state_dict = await context.storage_state()
            raw_state = json.dumps(state_dict, ensure_ascii=False).encode("utf-8")
            state_path = self.settings.user_storage_state_path(session.user_id)
            parsed = save_storage_state_atomic(state_path, raw_state)
            await self.browser.reset_session(state_path)
            self.scheduler.invalidate_user_session_cache(session.user_id)

            cookie_count = len(parsed["cookies"])
            if state == "authenticated" and auth_sel:
                health_status = "valid"
                detail = f"Authenticated via interactive browser login ({cookie_count} cookies)"
            else:
                health_status = "unknown"
                detail = f"Saved via interactive login ({cookie_count} cookies); click Verify."

            self.ledger.set_session_health(session.user_id, health_status, detail)
            self.ledger.add_audit_log(
                "interactive_login_succeeded",
                user_id=session.user_id,
                details={
                    "cookies": cookie_count,
                    "mode": mode,
                    "status": health_status,
                },
            )
            session.done = True
            session.close_reason = "saved"
            await self._send_json(
                session,
                {
                    "type": "saved",
                    "cookies": cookie_count,
                    "status": health_status,
                },
            )
            session.closed_event.set()
            return True
        except Exception as exc:
            logger.exception(
                "Failed saving interactive login storage_state for user_id=%s",
                session.user_id,
            )
            await self._send_json(
                session,
                {"type": "error", "code": "save_failed", "message": str(exc)},
            )
            return False
        finally:
            if not session.done:
                session.saving = False

    async def _handle_client_message(
        self,
        context: BrowserContext,
        session: _ActiveSession,
        raw: str,
    ) -> None:
        if len(raw.encode("utf-8", errors="ignore")) > MAX_WS_TEXT_BYTES:
            return
        try:
            msg = json.loads(raw)
        except Exception:
            return
        if not isinstance(msg, dict):
            return

        msg_type = msg.get("type")
        page = session.active_page
        session.last_activity_mono = time.monotonic()

        if msg_type == "cancel":
            session.close_reason = "cancelled"
            session.closed_event.set()
            return

        if msg_type == "ping":
            return

        if page is None or page.is_closed():
            return

        if msg_type == "reload":
            with suppress(Exception):
                await page.reload(
                    wait_until="domcontentloaded",
                    timeout=self.adapter.selectors.navigation_timeout_ms,
                )
            return

        if msg_type == "save_now":
            await self._persist_and_finish(context, page, session, mode="manual")
            return

        if msg_type == "mouse":
            action = msg.get("action")
            x = _clamp(msg.get("x"), 0.0, float(INTERACTIVE_VIEWPORT["width"]))
            y = _clamp(msg.get("y"), 0.0, float(INTERACTIVE_VIEWPORT["height"]))
            button = msg.get("button", "left")
            if button not in ALLOWED_MOUSE_BUTTONS:
                button = "left"
            with suppress(Exception):
                if action == "move":
                    await page.mouse.move(x, y)
                elif action == "down":
                    await page.mouse.move(x, y)
                    await page.mouse.down(button=button)
                elif action == "up":
                    await page.mouse.move(x, y)
                    await page.mouse.up(button=button)
                elif action == "click":
                    await page.mouse.click(x, y, button=button)
            return

        if msg_type == "wheel":
            x = _clamp(msg.get("x"), 0.0, float(INTERACTIVE_VIEWPORT["width"]))
            y = _clamp(msg.get("y"), 0.0, float(INTERACTIVE_VIEWPORT["height"]))
            dx = _clamp(msg.get("deltaX"), -1000.0, 1000.0)
            dy = _clamp(msg.get("deltaY"), -1000.0, 1000.0)
            with suppress(Exception):
                await page.mouse.move(x, y)
                await page.mouse.wheel(dx, dy)
            return

        if msg_type == "key":
            # Never log msg contents (could contain keystrokes of password/OTP)
            key = msg.get("key")
            action = msg.get("action", "press")
            if not isinstance(key, str) or key not in ALLOWED_KEYS:
                return
            normalized_key = "Space" if key == " " else key
            with suppress(Exception):
                if action == "down":
                    await page.keyboard.down(normalized_key)
                elif action == "up":
                    await page.keyboard.up(normalized_key)
                else:
                    await page.keyboard.press(normalized_key)
            return

        if msg_type in ("text", "paste"):
            # Never log msg contents (password / CAPTCHA / OTP)
            text = msg.get("text")
            if not isinstance(text, str) or not text or len(text) > MAX_TEXT_INPUT_CHARS:
                return
            with suppress(Exception):
                await page.keyboard.insert_text(text)

    async def run_websocket_session(self, websocket: WebSocket, session: _ActiveSession) -> None:
        """Run the live browser stream, input pump, and auto-auth monitor for a WebSocket."""
        session.websocket = websocket
        session.runner_task = asyncio.current_task()
        self.ledger.add_audit_log(
            "interactive_login_started",
            user_id=session.user_id,
            details={"username": session.username},
        )

        fallback_shot_cb: Callable[[], Any] | None = None

        try:
            async with self.browser.ephemeral_page_lease(
                viewport=INTERACTIVE_VIEWPORT,
                close_immediately=False,
            ) as (context, initial_page):
                page_lock = asyncio.Lock()

                async def _switch_to_page(target_page: Page) -> None:
                    nonlocal fallback_shot_cb
                    async with page_lock:
                        fallback_shot_cb = await self._attach_page(context, target_page, session)

                def _on_new_page(new_page: Page) -> None:
                    if session.done:
                        return

                    def _on_popup_close(_closed: Page) -> None:
                        remaining = [p for p in context.pages if not p.is_closed()]
                        if remaining and not session.done:
                            asyncio.create_task(_switch_to_page(remaining[-1]))

                    new_page.on("close", _on_popup_close)
                    asyncio.create_task(_switch_to_page(new_page))

                context.on("page", _on_new_page)
                await _switch_to_page(initial_page)
                await self._send_json(
                    session,
                    {
                        "type": "ready",
                        "width": INTERACTIVE_VIEWPORT["width"],
                        "height": INTERACTIVE_VIEWPORT["height"],
                        "timeout_seconds": self.settings.interactive_login_timeout_seconds,
                        "idle_seconds": self.settings.interactive_login_idle_seconds,
                    },
                )

                async def _initial_navigate() -> None:
                    try:
                        await initial_page.goto(
                            self.settings.broker_base_url,
                            wait_until="domcontentloaded",
                            timeout=self.adapter.selectors.navigation_timeout_ms,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        if session.closed_event.is_set():
                            return
                        logger.warning(
                            "Interactive login navigation error for user_id=%s: %s",
                            session.user_id,
                            exc,
                        )
                        await self._send_json(
                            session,
                            {
                                "type": "error",
                                "code": "navigation_failed",
                                "message": str(exc),
                            },
                        )

                async def _frame_sender() -> None:
                    while not session.closed_event.is_set():
                        get_task = asyncio.create_task(session.frame_queue.get())
                        close_task = asyncio.create_task(session.closed_event.wait())
                        done_set, pending = await asyncio.wait(
                            {get_task, close_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for p in pending:
                            p.cancel()
                        if pending:
                            await asyncio.gather(*pending, return_exceptions=True)
                        if close_task in done_set and session.closed_event.is_set():
                            break
                        if get_task in done_set:
                            jpg = get_task.result()
                            await self._send_bytes(session, jpg)

                async def _ws_receiver() -> None:
                    while not session.closed_event.is_set():
                        recv_task = asyncio.create_task(websocket.receive_text())
                        close_task = asyncio.create_task(session.closed_event.wait())
                        done_set, pending = await asyncio.wait(
                            {recv_task, close_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for p in pending:
                            p.cancel()
                        if pending:
                            await asyncio.gather(*pending, return_exceptions=True)
                        if close_task in done_set and session.closed_event.is_set():
                            break
                        if recv_task in done_set:
                            raw = recv_task.result()
                            await self._handle_client_message(context, session, raw)

                async def _monitor_loop() -> None:
                    while not session.closed_event.is_set():
                        now = time.monotonic()
                        elapsed = now - session.started_at_mono
                        idle_elapsed = now - session.last_activity_mono
                        rem_total = max(
                            0, int(self.settings.interactive_login_timeout_seconds - elapsed)
                        )
                        rem_idle = max(
                            0, int(self.settings.interactive_login_idle_seconds - idle_elapsed)
                        )
                        if rem_total <= 0:
                            session.close_reason = "timeout"
                            session.closed_event.set()
                            break
                        if rem_idle <= 0:
                            session.close_reason = "idle_timeout"
                            session.closed_event.set()
                            break

                        page = session.active_page
                        if page is not None and not page.is_closed() and not session.saving:
                            if fallback_shot_cb is not None:
                                await fallback_shot_cb()
                            state, _ = await self._classify_page_state(page)
                            await self._send_json(
                                session,
                                {
                                    "type": "status",
                                    "state": state,
                                    "remaining_seconds": rem_total,
                                    "idle_remaining_seconds": rem_idle,
                                    "url": _sanitize_url_for_client(page.url or ""),
                                },
                            )
                            if state == "authenticated":
                                session.auth_confirm_hits += 1
                                if session.auth_confirm_hits >= 2:
                                    await self._persist_and_finish(
                                        context, page, session, mode="auto"
                                    )
                                    break
                            else:
                                session.auth_confirm_hits = 0

                        with suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(
                                session.closed_event.wait(), timeout=MONITOR_POLL_SECONDS
                            )

                tasks = [
                    asyncio.create_task(_initial_navigate(), name="login-nav"),
                    asyncio.create_task(_frame_sender(), name="login-frame-sender"),
                    asyncio.create_task(_ws_receiver(), name="login-ws-receiver"),
                    asyncio.create_task(_monitor_loop(), name="login-monitor"),
                ]
                try:
                    await asyncio.gather(*tasks)
                except WebSocketDisconnect:
                    session.close_reason = session.close_reason or "client_disconnected"
                    session.closed_event.set()
                except Exception as exc:
                    logger.warning(
                        "Interactive login loop error for user_id=%s: %s",
                        session.user_id,
                        exc,
                    )
                    session.close_reason = session.close_reason or "error"
                    session.closed_event.set()
                finally:
                    session.closed_event.set()
                    for t in tasks:
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    await self._stop_cdp(session)

                    if not session.done and session.close_reason in (
                        "timeout",
                        "idle_timeout",
                        "preempted",
                        "cancelled",
                        "replaced",
                        "shutdown",
                    ):
                        await self._send_json(
                            session,
                            {"type": "closed", "reason": session.close_reason},
                        )
        except asyncio.CancelledError:
            session.close_reason = session.close_reason or "cancelled"
            raise
        except Exception as exc:
            logger.exception(
                "Failed launching browser for interactive login user_id=%s",
                session.user_id,
            )
            session.close_reason = session.close_reason or "browser_error"
            await self._send_json(
                session,
                {"type": "error", "code": "browser_failed", "message": str(exc)},
            )
        finally:
            reason = session.close_reason or "closed"
            if not session.done and reason != "saved":
                self.ledger.add_audit_log(
                    "interactive_login_ended",
                    user_id=session.user_id,
                    details={"reason": reason},
                )
            session.done = True
            session.closed_event.set()
            session.websocket = None
            session.active_page = None
            await self._stop_cdp(session)
            async with self._lock:
                if self._active is session:
                    self._active = None
