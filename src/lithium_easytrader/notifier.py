"""Notification dispatcher for console logging and optional Telegram Bot alerts."""

from __future__ import annotations

import logging
from typing import Protocol

import httpx

logger = logging.getLogger(__name__)


class Notifier(Protocol):
    """Protocol for async operational notifications."""

    async def notify(self, title: str, message: str, level: str = "INFO") -> None:
        """Send an operational alert."""


class ConsoleNotifier:
    """Logs operational alerts through standard Python logging."""

    async def notify(self, title: str, message: str, level: str = "INFO") -> None:
        lvl = getattr(logging, level.upper(), logging.INFO)
        logger.log(lvl, "[ALERT:%s] %s — %s", level.upper(), title, message)


class TelegramNotifier:
    """Sends alerts via Telegram Bot API without letting network errors crash execution."""

    def __init__(self, bot_token: str, chat_id: str, timeout_s: float = 8.0) -> None:
        self.bot_token = bot_token.strip()
        self.chat_id = chat_id.strip()
        self.timeout_s = timeout_s

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    async def notify(self, title: str, message: str, level: str = "INFO") -> None:
        if not self.enabled:
            return
        text = f"[{level.upper()}] {title}\n{message}"
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                resp = await client.post(
                    url,
                    json={
                        "chat_id": self.chat_id,
                        "text": text[:4000],
                        "disable_web_page_preview": True,
                    },
                )
                if resp.status_code >= 400:
                    logger.warning(
                        "Telegram alert failed with HTTP %s: %s",
                        resp.status_code,
                        resp.text[:200],
                    )
        except Exception as exc:
            logger.warning("Telegram alert error: %s", exc)


class CompositeNotifier:
    """Fans out alerts across multiple configured notifiers."""

    def __init__(self, notifiers: list[Notifier]) -> None:
        self._notifiers = notifiers

    async def notify(self, title: str, message: str, level: str = "INFO") -> None:
        for notifier in self._notifiers:
            try:
                await notifier.notify(title, message, level=level)
            except Exception as exc:
                logger.warning("Notifier %s raised unexpectedly: %s", type(notifier).__name__, exc)


def build_notifier(telegram_bot_token: str = "", telegram_chat_id: str = "") -> CompositeNotifier:
    """Construct default composite notifier from settings."""
    items: list[Notifier] = [ConsoleNotifier()]
    tg = TelegramNotifier(telegram_bot_token, telegram_chat_id)
    if tg.enabled:
        items.append(tg)
    return CompositeNotifier(items)
