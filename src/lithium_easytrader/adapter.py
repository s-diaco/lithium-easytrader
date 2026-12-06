"""Decoupled EasyTrader (https://d.easytrader.ir/) Playwright UI adapter."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from playwright.async_api import Locator, Page

from .config import SelectorsConfig
from .ledger import OrderRecord
from .timeutil import now_tehran

logger = logging.getLogger(__name__)

PERSIAN_ARABIC_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def normalize_numeric_text(text: str) -> str:
    """Convert Persian/Arabic digits to ASCII and strip grouping separators."""
    translated = text.translate(PERSIAN_ARABIC_DIGITS)
    return re.sub(r"[^\d]", "", translated)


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
class SubmitOutcome:
    """Result of executing or dry-running an order."""

    status: Literal["SUBMITTED", "DRY_RUN_DONE", "FAILED", "UNKNOWN"]
    detail: str
    screenshot_name: str | None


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
        timeout = timeout_ms if timeout_ms is not None else self.selectors.action_timeout_ms
        per_candidate = max(400, min(timeout, 2500))

        for raw_selector in candidates:
            selector = (
                raw_selector.format(**template_vars) if template_vars else raw_selector
            )
            locator = page.locator(selector).first
            try:
                state = "visible" if require_visible else "attached"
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

    async def check_session(self, page: Page) -> SessionCheckResult:
        """Navigate to trade_url and inspect whether session is authenticated."""
        await page.goto(
            self.selectors.trade_url,
            wait_until="domcontentloaded",
            timeout=self.selectors.navigation_timeout_ms,
        )
        # Allow brief SPA hydration / redirect check
        await page.wait_for_timeout(800)
        current_url = page.url

        if any(k in current_url.lower() for k in ("login", "signin", "sso", "auth")):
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

        auth_sel, _ = await self._find_first(
            page,
            self.selectors.authenticated_indicators,
            timeout_ms=3500,
        )
        if auth_sel:
            return SessionCheckResult(
                authenticated=True,
                status="valid",
                detail=f"Authenticated session verified (matched: {auth_sel})",
                url=current_url,
            )

        return SessionCheckResult(
            authenticated=False,
            status="unknown",
            detail=(
                "Neither authenticated nor login indicator matched; "
                "run verify-selectors against your live session"
            ),
            url=current_url,
        )

    async def inspect_selectors(
        self, page: Page, *, symbol: str | None = None
    ) -> list[SelectorProbe]:
        """Test all configured selector groups on the current page without clicking submit."""
        await page.goto(
            self.selectors.trade_url,
            wait_until="domcontentloaded",
            timeout=self.selectors.navigation_timeout_ms,
        )
        await page.wait_for_timeout(1000)

        groups: list[tuple[str, list[str], dict[str, str] | None]] = [
            ("authenticated_indicators", self.selectors.authenticated_indicators, None),
            ("login_indicators", self.selectors.login_indicators, None),
            ("symbol_search_input", self.selectors.symbol_search_input, None),
            ("buy_tab", self.selectors.buy_tab, None),
            ("sell_tab", self.selectors.sell_tab, None),
            ("quantity_input", self.selectors.quantity_input, None),
            ("price_input", self.selectors.price_input, None),
            ("submit_button", self.selectors.submit_button, None),
            ("confirm_button", self.selectors.confirm_button, None),
        ]
        if symbol:
            groups.append(
                (
                    "symbol_result_item_template",
                    self.selectors.symbol_result_item_template,
                    {"symbol": symbol},
                )
            )

        results: list[SelectorProbe] = []
        for name, candidates, tvars in groups:
            matched_sel: str | None = None
            matched_count = 0
            for raw_sel in candidates:
                sel = raw_sel.format(**tvars) if tvars else raw_sel
                try:
                    cnt = await page.locator(sel).count()
                    if cnt > 0:
                        matched_sel = sel
                        matched_count = cnt
                        break
                except Exception:
                    continue
            results.append(
                SelectorProbe(group=name, matched_selector=matched_sel, count=matched_count)
            )
        return results

    async def prewarm_order(self, page: Page, order: OrderRecord) -> str | None:
        """Navigate, verify auth, select symbol & side, populate qty/price, and verify readback."""
        session = await self.check_session(page)
        if not session.authenticated:
            await self._capture_screenshot(page, f"{order.order_key}_auth_fail")
            raise RuntimeError(f"Session not authenticated: {session.detail}")

        # Symbol selection if search input exists
        if self.selectors.symbol_search_input:
            sel_s, search_loc = await self._find_first(page, self.selectors.symbol_search_input)
            if search_loc is None:
                await self._capture_screenshot(page, f"{order.order_key}_prewarm_err")
                raise RuntimeError("Could not locate symbol_search_input using selectors.yaml")
            await search_loc.click()
            await search_loc.fill(order.symbol)
            if self.selectors.symbol_result_item_template:
                _, res_loc = await self._find_first(
                    page,
                    self.selectors.symbol_result_item_template,
                    template_vars={"symbol": order.symbol},
                )
                if res_loc is None:
                    await self._capture_screenshot(page, f"{order.order_key}_symbol_err")
                    raise RuntimeError(
                        f"Could not find symbol search result for {order.symbol!r}"
                    )
                await res_loc.click()

        # Select buy/sell side
        side_candidates = (
            self.selectors.buy_tab if order.side == "buy" else self.selectors.sell_tab
        )
        _, side_loc = await self._find_first(page, side_candidates)
        if side_loc is None:
            await self._capture_screenshot(page, f"{order.order_key}_side_err")
            raise RuntimeError(f"Could not locate {order.side}_tab selector")
        await side_loc.click()

        # Fill quantity & price
        _, qty_loc = await self._find_first(page, self.selectors.quantity_input)
        if qty_loc is None:
            await self._capture_screenshot(page, f"{order.order_key}_qty_err")
            raise RuntimeError("Could not locate quantity_input selector")
        await qty_loc.click()
        await qty_loc.fill(str(order.quantity))

        _, price_loc = await self._find_first(page, self.selectors.price_input)
        if price_loc is None:
            await self._capture_screenshot(page, f"{order.order_key}_price_err")
            raise RuntimeError("Could not locate price_input selector")
        await price_loc.click()
        await price_loc.fill(str(order.price))

        # Safety readback verification before arming
        qty_actual = normalize_numeric_text(await qty_loc.input_value())
        price_actual = normalize_numeric_text(await price_loc.input_value())
        if qty_actual != str(order.quantity):
            await self._capture_screenshot(page, f"{order.order_key}_qty_mismatch")
            raise RuntimeError(
                f"Quantity readback mismatch: expected {order.quantity}, got {qty_actual!r}"
            )
        if price_actual != str(order.price):
            await self._capture_screenshot(page, f"{order.order_key}_price_mismatch")
            raise RuntimeError(
                f"Price readback mismatch: expected {order.price}, got {price_actual!r}"
            )

        # Ensure submit button is ready on screen
        _, submit_loc = await self._find_first(page, self.selectors.submit_button)
        if submit_loc is None:
            await self._capture_screenshot(page, f"{order.order_key}_submit_missing")
            raise RuntimeError("Could not locate submit_button during prewarm")

        return await self._capture_screenshot(page, f"{order.order_key}_prewarm")

    async def execute_prepared_order(
        self,
        page: Page,
        order: OrderRecord,
        *,
        effective_dry_run: bool,
    ) -> SubmitOutcome:
        """Execute final submit (or stop safely in dry-run) on an already-prewarmed page."""
        _, submit_loc = await self._find_first(
            page, self.selectors.submit_button, timeout_ms=2000
        )
        if submit_loc is None:
            shot = await self._capture_screenshot(page, f"{order.order_key}_submit_missing")
            return SubmitOutcome(
                status="FAILED",
                detail="Submit button disappeared before trigger",
                screenshot_name=shot,
            )

        if effective_dry_run:
            shot = await self._capture_screenshot(page, f"{order.order_key}_dryrun")
            return SubmitOutcome(
                status="DRY_RUN_DONE",
                detail="Dry-run completed; order inputs verified without clicking final submit.",
                screenshot_name=shot,
            )

        # Live order click
        await submit_loc.click(timeout=self.selectors.action_timeout_ms)

        if self.selectors.confirm_button:
            _, confirm_loc = await self._find_first(
                page,
                self.selectors.confirm_button,
                timeout_ms=2500,
            )
            if confirm_loc is not None:
                await confirm_loc.click(timeout=self.selectors.action_timeout_ms)

        # Poll briefly for explicit success or error indicator
        deadline_ms = self.selectors.confirm_wait_ms
        elapsed = 0
        step = 150
        while elapsed <= deadline_ms:
            err_match = await self._any_visible_now(page, self.selectors.error_indicators)
            if err_match:
                shot = await self._capture_screenshot(page, f"{order.order_key}_rejected")
                return SubmitOutcome(
                    status="FAILED",
                    detail=f"Broker rejected order (matched error indicator: {err_match})",
                    screenshot_name=shot,
                )
            ok_match = await self._any_visible_now(page, self.selectors.success_indicators)
            if ok_match:
                shot = await self._capture_screenshot(page, f"{order.order_key}_submitted")
                return SubmitOutcome(
                    status="SUBMITTED",
                    detail=f"Order submitted (matched success indicator: {ok_match})",
                    screenshot_name=shot,
                )
            await page.wait_for_timeout(step)
            elapsed += step

        # Click happened, outcome ambiguous -> UNKNOWN (never auto-retry!)
        shot = await self._capture_screenshot(page, f"{order.order_key}_unknown")
        return SubmitOutcome(
            status="UNKNOWN",
            detail=(
                "Submit clicked, but neither success nor error indicator appeared before timeout. "
                "Check EasyTrader open orders manually."
            ),
            screenshot_name=shot,
        )
