"""Resource ownership tests: no external pages or broker requests."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from lithium_easytrader.browser import BrowserManager


class Context:
    def __init__(self):
        self.pages = []
        self.closed = False
        self.new_page = AsyncMock(side_effect=self.make_page)

    async def make_page(self):
        page = SimpleNamespace()

        async def close():
            self.pages.remove(page)

        page.close = AsyncMock(side_effect=close)
        self.pages.append(page)
        return page

    async def close(self):
        self.closed = True
        self.pages.clear()


def manager(tmp_path, monkeypatch):
    browser = BrowserManager(tmp_path / "state.json", idle_close_seconds=0.01)
    contexts = []

    async def new_context(**kwargs):
        context = Context()
        contexts.append(context)
        return context

    raw = SimpleNamespace(
        new_context=AsyncMock(side_effect=new_context),
        close=AsyncMock(),
        is_connected=lambda: True,
    )
    pw = SimpleNamespace(
        chromium=SimpleNamespace(launch=AsyncMock(return_value=raw)), stop=AsyncMock()
    )
    monkeypatch.setattr(
        "lithium_easytrader.browser.async_playwright",
        lambda: SimpleNamespace(start=AsyncMock(return_value=pw)),
    )
    return browser, raw, pw, contexts


@pytest.mark.parametrize("ephemeral", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
async def test_page_creation_failure_releases_all_resources(
    tmp_path, monkeypatch, ephemeral, cancel
):
    browser, raw, pw, contexts = manager(tmp_path, monkeypatch)
    context = Context()
    context.new_page.side_effect = asyncio.CancelledError() if cancel else RuntimeError("new page")
    raw.new_context.side_effect = None
    raw.new_context.return_value = context
    lease = browser.ephemeral_page_lease() if ephemeral else browser.page_lease()
    with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
        async with lease:
            pytest.fail("acquisition should fail")
    assert context.closed
    assert browser._total_leases_locked() == 0
    assert not browser.is_running
    pw.stop.assert_awaited_once()


@pytest.mark.parametrize("phase", ["launch", "context"])
async def test_partial_start_failure_stops_driver(tmp_path, monkeypatch, phase):
    browser, raw, pw, contexts = manager(tmp_path, monkeypatch)
    target = pw.chromium.launch if phase == "launch" else raw.new_context
    target.side_effect = RuntimeError(phase)
    with pytest.raises(RuntimeError, match=phase):
        async with browser.page_lease():
            pass
    assert not browser.is_running
    assert not browser._contexts
    pw.stop.assert_awaited_once()


async def test_idle_cleanup_does_not_cancel_itself(tmp_path, monkeypatch):
    browser, raw, pw, contexts = manager(tmp_path, monkeypatch)
    async with browser.page_lease():
        assert browser.is_running
    idle = browser._idle_task
    await asyncio.wait_for(idle, 1)
    assert not idle.cancelled()
    assert not browser.is_running
    assert contexts[0].closed
    raw.close.assert_awaited_once()
    pw.stop.assert_awaited_once()


async def test_overlapping_leases_preserve_active_page_and_reset(tmp_path, monkeypatch):
    browser, raw, pw, contexts = manager(tmp_path, monkeypatch)
    async with browser.page_lease(close_immediately=True):
        async with browser.page_lease(close_immediately=True):
            assert len(contexts) == 1
            assert browser._total_leases_locked() == 2
            await browser.reset_session(browser.default_storage_state_path)
        assert browser.is_running
        assert not contexts[0].closed
        assert browser._total_leases_locked() == 1
    assert not browser.is_running
    assert contexts[0].closed


async def test_failed_second_page_does_not_close_first(tmp_path, monkeypatch):
    browser, raw, pw, contexts = manager(tmp_path, monkeypatch)
    async with browser.page_lease(close_immediately=True):
        contexts[0].new_page.side_effect = RuntimeError("second page")
        with pytest.raises(RuntimeError):
            async with browser.page_lease():
                pass
        assert browser._total_leases_locked() == 1
        assert not contexts[0].closed
    assert not browser.is_running


async def test_repeated_immediate_leases_return_to_zero(tmp_path, monkeypatch):
    browser, raw, pw, contexts = manager(tmp_path, monkeypatch)
    for _ in range(10):
        async with browser.ephemeral_page_lease(close_immediately=True):
            assert browser._total_leases_locked() == 1
        assert not browser._contexts and not browser._ephemeral_contexts
        assert not browser.is_running
    assert all(context.closed and not context.pages for context in contexts)
