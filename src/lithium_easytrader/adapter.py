"""Decoupled EasyTrader (https://d.easytrader.ir/) Playwright UI adapter."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page

from .config import SelectorsConfig
from .ledger import OrderRecord
from .timeutil import now_tehran

logger = logging.getLogger(__name__)

PERSIAN_ARABIC_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
AUTH_CALLBACK_PATHS = ("auth-callback", "oidc-callback", "signin-oidc", "/auth/callback")
LOGIN_PATH_RE = re.compile(r"(^|[./_-])(login|signin|sso|auth)([./_-]|$)")


def normalize_numeric_text(text: str) -> str:
    """Convert Persian/Arabic digits to ASCII and strip grouping separators."""
    translated = text.translate(PERSIAN_ARABIC_DIGITS)
    return re.sub(r"[^\d]", "", translated)


def is_auth_callback_url(url: str) -> bool:
    """Return True if URL is an OIDC/SSO callback route currently exchanging tokens."""
    path = urlparse(url).path.lower()
    return any(marker in path for marker in AUTH_CALLBACK_PATHS)


def is_login_redirect_url(url: str) -> bool:
    """Return True if URL host/path (excluding query params & auth callbacks) indicates login."""
    if is_auth_callback_url(url):
        return False
    parsed = urlparse(url)
    target = f"{parsed.netloc}{parsed.path}".lower()
    return bool(LOGIN_PATH_RE.search(target))


@dataclass(frozen=True, slots=True)
class SessionCheckResult:
    """Result of verifying EasyTrader authentication status."""

    authenticated: bool
    status: Literal["valid", "expired", "unknown"]
    detail: str
    url: str


@dataclass(frozen=True, slots=True)
class SelectorProbe:
    """Diagnostic match outcome for a selector group."""

    group: str
    matched_selector: str | None
    count: int


@dataclass(frozen=True, slots=True)
class PrewarmResult:
    """Result of pre-warming an order ticket, carrying the pre-bound submit handle."""

    screenshot_name: str | None
    submit_selector: str | None
    submit_locator: Locator | None = None


@dataclass(frozen=True, slots=True)
class SubmitOutcome:
    """Result of executing or dry-running an order."""

    status: Literal["SUBMITTED", "DRY_RUN_DONE", "FAILED", "UNKNOWN"]
    detail: str
    screenshot_name: str | None
    attempts: int = 1


@asynccontextmanager
async def _noop_slot():
    yield


class EasyTraderAdapter:
    """Encapsulates all d.easytrader.ir page interactions using selectors.yaml."""

    def __init__(self, selectors: SelectorsConfig, artifacts_dir: Path) -> None:
        self.selectors = selectors
        self.artifacts_dir = artifacts_dir
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)

    async def _find_first(
        self,
        page: Page,
        candidates: list[str],
        *,
        timeout_ms: int | None = None,
        require_visible: bool = True,
        template_vars: dict[str, str] | None = None,
    ) -> tuple[str | None, Locator | None]:
        resolved = [
            raw_selector.format(**template_vars) if template_vars else raw_selector
            for raw_selector in candidates
        ]
        # Fast non-blocking pass avoids waiting per-candidate when a later fallback matches
        for selector in resolved:
            locator = page.locator(selector).first
            try:
                if await locator.count() > 0 and (
                    not require_visible or await locator.is_visible()
                ):
                    return selector, locator
            except Exception:
                continue

        timeout = timeout_ms if timeout_ms is not None else self.selectors.action_timeout_ms
        per_candidate = max(400, min(timeout, 2500))
        state = "visible" if require_visible else "attached"

        for selector in resolved:
            locator = page.locator(selector).first
            try:
                await locator.wait_for(state=state, timeout=per_candidate)
                return selector, locator
            except Exception:
                continue
        return None, None

    async def _any_visible_now(
        self, page: Page, candidates: list[str]
    ) -> str | None:
        for selector in candidates:
            try:
                loc = page.locator(selector).first
                if await loc.count() > 0 and await loc.is_visible():
                    return selector
            except Exception:
                continue
        return None

    async def _mark_visible_indicators(
        self, page: Page, candidates: list[str]
    ) -> None:
        """Record currently visible indicator nodes so retries ignore stale toasts."""
        js_mark = (
            "(el, t) => { (window.__leSeenIndicators ||= new WeakMap()).set(el, t); }"
        )
        for selector in candidates:
            try:
                loc = page.locator(selector)
                cnt = await loc.count()
                for idx in range(cnt):
                    item = loc.nth(idx)
                    if not await item.is_visible():
                        continue
                    text = (await item.inner_text()).strip()
                    await item.evaluate(js_mark, text)
            except Exception:
                continue

    async def _find_fresh_visible_indicator(
        self, page: Page, candidates: list[str]
    ) -> tuple[str, str] | None:
        """Return (selector, text) for a visible indicator not previously marked stale."""
        js_get = (
            "(el) => (window.__leSeenIndicators ? window.__leSeenIndicators.get(el) : undefined)"
        )
        for selector in candidates:
            try:
                loc = page.locator(selector)
                cnt = await loc.count()
                for idx in range(cnt):
                    item = loc.nth(idx)
                    if not await item.is_visible():
                        continue
                    text = (await item.inner_text()).strip()
                    seen_prev = await item.evaluate(js_get)
                    if seen_prev is None or seen_prev != text:
                        return selector, text
            except Exception:
                continue
        return None

    def _is_retryable_rejection(self, error_text: str) -> bool:
        keywords = [kw.strip() for kw in self.selectors.retry_error_keywords if kw.strip()]
        if not keywords:
            return True
        lowered = error_text.lower()
        return any(kw.lower() in lowered for kw in keywords)

    async def _probe_group(
        self,
        page: Page,
        group: str,
        candidates: list[str],
        *,
        template_vars: dict[str, str] | None = None,
    ) -> SelectorProbe:
        matched_sel: str | None = None
        matched_count = 0
        for raw_sel in candidates:
            sel = raw_sel.format(**template_vars) if template_vars else raw_sel
            try:
                cnt = await page.locator(sel).count()
                if cnt > 0:
                    matched_sel = sel
                    matched_count = cnt
                    break
            except Exception:
                continue
        return SelectorProbe(group=group, matched_selector=matched_sel, count=matched_count)

    async def _goto_and_settle(self, page: Page) -> None:
        """Navigate to trade_url and wait for OIDC /auth-callback and SPA hydration to settle."""
        await page.goto(
            self.selectors.trade_url,
            wait_until="domcontentloaded",
            timeout=self.selectors.navigation_timeout_ms,
        )
        settle_seconds = max(0.5, self.selectors.navigation_timeout_ms / 1000.0)
        deadline = time.monotonic() + settle_seconds
        while True:
            if await self._any_visible_now(page, self.selectors.login_indicators):
                return
            current_url = page.url
            if (
                not is_auth_callback_url(current_url)
                and not is_login_redirect_url(current_url)
                and await self._any_visible_now(page, self.selectors.authenticated_indicators)
            ):
                return
            if time.monotonic() >= deadline:
                return
            await page.wait_for_timeout(250)

    async def _ensure_search_open(
        self, page: Page
    ) -> tuple[str | None, Locator | None, str | None]:
        """Open symbol search drawer if needed and return (input_sel, input_loc, trigger_sel)."""
        if await self._any_visible_now(page, self.selectors.symbol_search_input):
            sel, loc = await self._find_first(page, self.selectors.symbol_search_input)
            return sel, loc, None

        trigger_sel: str | None = None
        if self.selectors.symbol_search_trigger:
            trigger_sel, trigger_loc = await self._find_first(
                page, self.selectors.symbol_search_trigger, timeout_ms=3000
            )
            if trigger_loc is not None:
                await trigger_loc.click(timeout=self.selectors.action_timeout_ms)
                await page.wait_for_timeout(300)

        sel, loc = await self._find_first(page, self.selectors.symbol_search_input)
        return sel, loc, trigger_sel

    @staticmethod
    def _order_shot_prefix(order: OrderRecord, label: str) -> str:
        return f"u{order.user_id}__{order.order_key}_{label}"

    async def _capture_screenshot(self, page: Page, prefix: str) -> str | None:
        ts = now_tehran().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        safe_prefix = re.sub(r"[^A-Za-z0-9_.-]+", "_", prefix)
        filename = f"{safe_prefix}_{ts}.png"
        target = self.artifacts_dir / filename
        try:
            await page.screenshot(path=str(target), full_page=False)
            return filename
        except Exception as exc:
            logger.warning("Failed to capture screenshot %s: %s", filename, exc)
            return None

    async def _check_login_or_redirect(self, page: Page) -> SessionCheckResult | None:
        current_url = page.url
        if is_login_redirect_url(current_url):
            return SessionCheckResult(
                authenticated=False,
                status="expired",
                detail=f"Redirected to login URL ({current_url})",
                url=current_url,
            )
        login_match = await self._any_visible_now(page, self.selectors.login_indicators)
        if login_match:
            return SessionCheckResult(
                authenticated=False,
                status="expired",
                detail=f"Login prompt visible (matched selector: {login_match})",
                url=current_url,
            )
        return None

    async def check_session(self, page: Page) -> SessionCheckResult:
        """Navigate to trade_url and inspect whether session is authenticated."""
        await self._goto_and_settle(page)
        if expired := await self._check_login_or_redirect(page):
            return expired

        # Allow a brief bounded grace if OIDC /auth-callback is finishing token exchange
        if is_auth_callback_url(page.url):
            grace_s = min(3.0, max(0.3, self.selectors.navigation_timeout_ms / 4000.0))
            cb_deadline = time.monotonic() + grace_s
            while is_auth_callback_url(page.url) and time.monotonic() < cb_deadline:
                await page.wait_for_timeout(200)
                if expired := await self._check_login_or_redirect(page):
                    return expired
            if is_auth_callback_url(page.url):
                return SessionCheckResult(
                    authenticated=False,
                    status="expired",
                    detail=f"OIDC auth callback did not complete in time ({page.url})",
                    url=page.url,
                )

        # Poll all authenticated/login indicators concurrently within one bounded window
        poll_deadline = time.monotonic() + 3.5
        while True:
            if expired := await self._check_login_or_redirect(page):
                return expired
            auth_sel = await self._any_visible_now(page, self.selectors.authenticated_indicators)
            if auth_sel:
                return SessionCheckResult(
                    authenticated=True,
                    status="valid",
                    detail=f"Authenticated session verified (matched: {auth_sel})",
                    url=page.url,
                )
            if time.monotonic() >= poll_deadline:
                break
            await page.wait_for_timeout(150)

        return SessionCheckResult(
            authenticated=False,
            status="unknown",
            detail=(
                "Neither authenticated nor login indicator matched; "
                "run verify-selectors against your live session"
            ),
            url=page.url,
        )

    async def inspect_selectors(
        self, page: Page, *, symbol: str | None = None
    ) -> list[SelectorProbe]:
        """Test all configured selector groups on the current page without clicking submit."""
        await self._goto_and_settle(page)
        await page.wait_for_timeout(500)

        results: list[SelectorProbe] = [
            await self._probe_group(
                page, "authenticated_indicators", self.selectors.authenticated_indicators
            ),
            await self._probe_group(page, "login_indicators", self.selectors.login_indicators),
            await self._probe_group(
                page, "symbol_search_trigger", self.selectors.symbol_search_trigger
            ),
        ]

        # Open symbol search drawer briefly if needed so search input/results can be probed
        _, search_loc, opened_by_trigger = await self._ensure_search_open(page)
        results.append(
            await self._probe_group(
                page, "symbol_search_input", self.selectors.symbol_search_input
            )
        )
        if symbol:
            if search_loc is not None:
                await search_loc.fill(symbol)
            res_sel, res_loc = await self._find_first(
                page,
                self.selectors.symbol_result_item_template,
                timeout_ms=2500,
                require_visible=False,
                template_vars={"symbol": symbol},
            )
            res_count = await page.locator(res_sel).count() if res_sel else 0
            results.append(
                SelectorProbe(
                    group="symbol_result_item_template",
                    matched_selector=res_sel,
                    count=res_count,
                )
            )
            if res_loc is not None:
                await res_loc.click()
                await page.wait_for_timeout(600)
                opened_by_trigger = None

        if opened_by_trigger is not None:
            # Close the search drawer so it doesn't intercept clicks on buy_tab
            await page.locator(opened_by_trigger).first.click()
            await page.wait_for_timeout(300)

        buy_probe = await self._probe_group(page, "buy_tab", self.selectors.buy_tab)
        sell_probe = await self._probe_group(page, "sell_tab", self.selectors.sell_tab)
        results.extend([buy_probe, sell_probe])

        # EasyTrader mounts quantity/price/submit inputs only after opening Buy/Sell ticket
        if (
            not await self._any_visible_now(page, self.selectors.quantity_input)
            and buy_probe.matched_selector
        ):
            await page.locator(buy_probe.matched_selector).first.click()
            await page.wait_for_timeout(500)

        for name, candidates in (
            ("quantity_input", self.selectors.quantity_input),
            ("price_input", self.selectors.price_input),
            ("submit_button", self.selectors.submit_button),
            ("confirm_button", self.selectors.confirm_button),
        ):
            results.append(await self._probe_group(page, name, candidates))
        return results

    async def _select_symbol(self, page: Page, order: OrderRecord) -> None:
        """Search and select the order's symbol using configured search selectors."""
        _, search_loc, _ = await self._ensure_search_open(page)
        if search_loc is None:
            await self._capture_screenshot(page, self._order_shot_prefix(order, "prewarm_err"))
            raise RuntimeError("Could not locate symbol_search_input using selectors.yaml")

        timeout = self.selectors.action_timeout_ms
        await search_loc.click(timeout=timeout)
        await search_loc.fill(order.symbol, timeout=timeout)
        if not self.selectors.symbol_result_item_template:
            return

        _, res_loc = await self._find_first(
            page,
            self.selectors.symbol_result_item_template,
            template_vars={"symbol": order.symbol},
        )
        if res_loc is None:
            await self._capture_screenshot(page, self._order_shot_prefix(order, "symbol_err"))
            raise RuntimeError(f"Could not find symbol search result for {order.symbol!r}")

        try:
            await res_loc.click(timeout=timeout, no_wait_after=True)
        except PlaywrightError:
            _, retry_loc = await self._find_first(
                page,
                self.selectors.symbol_result_item_template,
                template_vars={"symbol": order.symbol},
            )
            if retry_loc is None:
                raise
            await retry_loc.click(timeout=timeout, no_wait_after=True)
        await page.wait_for_timeout(400)

    async def prewarm_order(self, page: Page, order: OrderRecord) -> PrewarmResult:
        """Navigate, verify auth, select symbol & side, populate qty/price, and pre-bind submit."""
        session = await self.check_session(page)
        if not session.authenticated:
            await self._capture_screenshot(page, self._order_shot_prefix(order, "auth_fail"))
            raise RuntimeError(f"Session not authenticated: {session.detail}")

        timeout = self.selectors.action_timeout_ms
        shot_taken_on_err = False

        async def _fail_with_shot(label: str, msg: str) -> None:
            nonlocal shot_taken_on_err
            shot_taken_on_err = True
            await self._capture_screenshot(page, self._order_shot_prefix(order, label))
            raise RuntimeError(msg)

        try:
            if self.selectors.symbol_search_input:
                try:
                    await self._select_symbol(page, order)
                except RuntimeError:
                    shot_taken_on_err = True
                    raise

            # Select buy/sell side
            side_candidates = (
                self.selectors.buy_tab if order.side == "buy" else self.selectors.sell_tab
            )
            _, side_loc = await self._find_first(page, side_candidates)
            if side_loc is None:
                await _fail_with_shot("side_err", f"Could not locate {order.side}_tab selector")
            assert side_loc is not None
            await side_loc.click(timeout=timeout, no_wait_after=True)

            # Fill quantity & price
            _, qty_loc = await self._find_first(page, self.selectors.quantity_input)
            if qty_loc is None:
                await _fail_with_shot("qty_err", "Could not locate quantity_input selector")
            assert qty_loc is not None
            await qty_loc.click(timeout=timeout)
            await qty_loc.fill(str(order.quantity), timeout=timeout)

            _, price_loc = await self._find_first(page, self.selectors.price_input)
            if price_loc is None:
                await _fail_with_shot("price_err", "Could not locate price_input selector")
            assert price_loc is not None
            await price_loc.click(timeout=timeout)
            await price_loc.fill(str(order.price), timeout=timeout)

            # Safety readback verification before arming
            qty_actual = normalize_numeric_text(await qty_loc.input_value())
            price_actual = normalize_numeric_text(await price_loc.input_value())
            if qty_actual != str(order.quantity):
                await _fail_with_shot(
                    "qty_mismatch",
                    f"Quantity readback mismatch: expected {order.quantity}, got {qty_actual!r}",
                )
            if price_actual != str(order.price):
                await _fail_with_shot(
                    "price_mismatch",
                    f"Price readback mismatch: expected {order.price}, got {price_actual!r}",
                )

            # Ensure submit button is ready on screen and pre-bind locator for fast click at T
            submit_sel, submit_loc = await self._find_first(page, self.selectors.submit_button)
            if submit_loc is None:
                await _fail_with_shot(
                    "submit_missing",
                    "Could not locate submit_button during prewarm",
                )

            shot = await self._capture_screenshot(page, self._order_shot_prefix(order, "prewarm"))
            return PrewarmResult(
                screenshot_name=shot,
                submit_selector=submit_sel,
                submit_locator=submit_loc,
            )
        except Exception:
            if not shot_taken_on_err:
                await self._capture_screenshot(page, self._order_shot_prefix(order, "prewarm_err"))
            raise

    async def _resolve_submit_locator(
        self,
        page: Page,
        prepared: PrewarmResult | None,
        *,
        prefer_prebound: bool,
    ) -> Locator | None:
        if prefer_prebound and prepared is not None:
            if prepared.submit_locator is not None:
                return prepared.submit_locator
            if prepared.submit_selector:
                return page.locator(prepared.submit_selector).first

        if prepared is not None and prepared.submit_selector:
            loc = page.locator(prepared.submit_selector).first
            try:
                if await loc.count() > 0 and await loc.is_visible():
                    return loc
            except Exception:
                pass

        _, submit_loc = await self._find_first(
            page, self.selectors.submit_button, timeout_ms=2000
        )
        return submit_loc

    async def _click_submit_attempt(
        self,
        page: Page,
        prepared: PrewarmResult | None,
        *,
        prefer_prebound: bool,
        acquire_slot: Callable[[], AbstractAsyncContextManager[None]],
    ) -> bool:
        """Acquire pacing slot and click submit, falling back once if prebound node detached."""
        submit_loc = await self._resolve_submit_locator(
            page, prepared, prefer_prebound=prefer_prebound
        )
        if submit_loc is None:
            return False

        try:
            async with acquire_slot():
                await submit_loc.click(timeout=self.selectors.action_timeout_ms)
            return True
        except PlaywrightError:
            if not prefer_prebound:
                raise
            # Prebound handle may have detached if SPA re-rendered before T; re-locate once
            _, fallback_loc = await self._find_first(
                page, self.selectors.submit_button, timeout_ms=2000
            )
            if fallback_loc is None:
                return False
            async with acquire_slot():
                await fallback_loc.click(timeout=self.selectors.action_timeout_ms)
            return True

    async def _poll_submission_outcome(
        self, page: Page
    ) -> tuple[Literal["SUBMITTED", "FAILED", "UNKNOWN"], str, str]:
        """Poll briefly for fresh success or error indicator; return (status, match_sel, text)."""
        deadline_ms = self.selectors.confirm_wait_ms
        step_ms = self.selectors.confirm_poll_ms
        elapsed = 0
        while elapsed <= deadline_ms:
            err_hit = await self._find_fresh_visible_indicator(
                page, self.selectors.error_indicators
            )
            if err_hit is not None:
                return "FAILED", err_hit[0], err_hit[1]
            ok_hit = await self._find_fresh_visible_indicator(
                page, self.selectors.success_indicators
            )
            if ok_hit is not None:
                return "SUBMITTED", ok_hit[0], ok_hit[1]
            await page.wait_for_timeout(step_ms)
            elapsed += step_ms
        return "UNKNOWN", "", ""

    async def execute_prepared_order(
        self,
        page: Page,
        order: OrderRecord,
        *,
        effective_dry_run: bool,
        prepared: PrewarmResult | None = None,
        retry_max_attempts: int = 1,
        retry_window_ms: int = 0,
        retry_interval_ms: int = 350,
        acquire_submit_slot: Callable[[], AbstractAsyncContextManager[None]] | None = None,
        should_continue: Callable[[], Awaitable[bool]] | None = None,
        on_retry_rejection: Callable[[int, str], Awaitable[None]] | None = None,
    ) -> SubmitOutcome:
        """Execute final submit (or bounded SEO-compliant retries) on an already-prewarmed page."""
        if effective_dry_run:
            _, submit_loc = await self._find_first(
                page, self.selectors.submit_button, timeout_ms=2000
            )
            if submit_loc is None:
                shot = await self._capture_screenshot(
                    page, self._order_shot_prefix(order, "submit_missing")
                )
                return SubmitOutcome(
                    status="FAILED",
                    detail="Submit button disappeared before trigger",
                    screenshot_name=shot,
                    attempts=0,
                )
            shot = await self._capture_screenshot(page, self._order_shot_prefix(order, "dryrun"))
            return SubmitOutcome(
                status="DRY_RUN_DONE",
                detail="Dry-run completed; order inputs verified without clicking final submit.",
                screenshot_name=shot,
                attempts=0,
            )

        slot_factory = acquire_submit_slot or _noop_slot
        max_attempts = max(1, retry_max_attempts)
        loop_start_mono = time.perf_counter()
        last_click_mono: float | None = None
        last_err_detail = ""
        clicks_sent = 0
        all_indicators = list(self.selectors.error_indicators) + list(
            self.selectors.success_indicators
        )

        for attempt in range(1, max_attempts + 1):
            if attempt > 1:
                if should_continue is not None and not await should_continue():
                    shot = await self._capture_screenshot(
                        page, self._order_shot_prefix(order, "aborted")
                    )
                    return SubmitOutcome(
                        status="FAILED",
                        detail=f"Retry aborted before attempt {attempt}: {last_err_detail}",
                        screenshot_name=shot,
                        attempts=clicks_sent,
                    )
                await self._mark_visible_indicators(page, all_indicators)
                if acquire_submit_slot is None and last_click_mono is not None:
                    wait_s = (retry_interval_ms / 1000.0) - (
                        time.perf_counter() - last_click_mono
                    )
                    if wait_s > 0:
                        await asyncio.sleep(wait_s)

            clicked_now = False
            try:
                clicked_now = await self._click_submit_attempt(
                    page,
                    prepared,
                    prefer_prebound=(attempt == 1),
                    acquire_slot=slot_factory,
                )
                if not clicked_now:
                    shot = await self._capture_screenshot(
                        page, self._order_shot_prefix(order, "submit_missing")
                    )
                    detail = (
                        "Submit button disappeared before trigger"
                        if attempt == 1
                        else (
                            f"Submit button disappeared before attempt {attempt} "
                            f"({last_err_detail})"
                        )
                    )
                    return SubmitOutcome(
                        status="FAILED",
                        detail=detail,
                        screenshot_name=shot,
                        attempts=clicks_sent,
                    )

                clicks_sent += 1
                last_click_mono = time.perf_counter()

                if self.selectors.confirm_button:
                    _, confirm_loc = await self._find_first(
                        page,
                        self.selectors.confirm_button,
                        timeout_ms=2500,
                    )
                    if confirm_loc is not None:
                        await confirm_loc.click(timeout=self.selectors.action_timeout_ms)

                outcome_status, match_sel, match_text = await self._poll_submission_outcome(page)
            except Exception as exc:
                if clicked_now:
                    # A live click already fired on this attempt; lock as UNKNOWN
                    shot = await self._capture_screenshot(
                        page, self._order_shot_prefix(order, "unknown")
                    )
                    return SubmitOutcome(
                        status="UNKNOWN",
                        detail=(
                            f"Error after live submit click on attempt {clicks_sent}: {exc}. "
                            "Check EasyTrader open orders manually."
                        ),
                        screenshot_name=shot,
                        attempts=clicks_sent,
                    )
                raise

            if outcome_status == "SUBMITTED":
                shot = await self._capture_screenshot(
                    page, self._order_shot_prefix(order, "submitted")
                )
                suffix = f" on attempt {clicks_sent}" if clicks_sent > 1 else ""
                return SubmitOutcome(
                    status="SUBMITTED",
                    detail=f"Order submitted{suffix} (matched success indicator: {match_sel})",
                    screenshot_name=shot,
                    attempts=clicks_sent,
                )

            if outcome_status == "UNKNOWN":
                # Click happened, outcome ambiguous -> UNKNOWN (never auto-retry!)
                shot = await self._capture_screenshot(
                    page, self._order_shot_prefix(order, "unknown")
                )
                return SubmitOutcome(
                    status="UNKNOWN",
                    detail=(
                        "Submit clicked, but neither success nor error indicator appeared before "
                        "timeout. Check EasyTrader open orders manually."
                    ),
                    screenshot_name=shot,
                    attempts=clicks_sent,
                )

            # Explicit broker rejection (outcome_status == "FAILED")
            err_snippet = f" — {match_text[:140]}" if match_text else ""
            last_err_detail = (
                f"Broker rejected order on attempt {clicks_sent} "
                f"(matched error indicator: {match_sel}{err_snippet})"
            )

            next_earliest_ms = (
                ((last_click_mono - loop_start_mono) * 1000.0) + retry_interval_ms
                if last_click_mono is not None
                else float("inf")
            )
            can_retry = (
                attempt < max_attempts
                and retry_window_ms > 0
                and next_earliest_ms <= retry_window_ms
                and self._is_retryable_rejection(match_text)
            )
            if can_retry:
                if on_retry_rejection is not None:
                    await on_retry_rejection(clicks_sent, last_err_detail)
                continue

            shot = await self._capture_screenshot(page, self._order_shot_prefix(order, "rejected"))
            return SubmitOutcome(
                status="FAILED",
                detail=last_err_detail,
                screenshot_name=shot,
                attempts=clicks_sent,
            )

        shot = await self._capture_screenshot(page, self._order_shot_prefix(order, "rejected"))
        return SubmitOutcome(
            status="FAILED",
            detail=last_err_detail or "Order submission failed after retries",
            screenshot_name=shot,
            attempts=clicks_sent,
        )
