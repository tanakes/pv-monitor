"""Telegram delivery through the Bot API (no extra dependency, just requests)."""

from __future__ import annotations

import html
import logging

import requests

log = logging.getLogger(__name__)

API_TEMPLATE = "https://api.telegram.org/bot{token}/{method}"


def esc(value: str) -> str:
    """Escape text for Telegram's HTML parse mode."""
    return html.escape(value or "", quote=False)


def _call(token: str, method: str, payload: dict, timeout: int = 20) -> dict:
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set (see .env)")
    url = API_TEMPLATE.format(token=token, method=method)
    response = requests.post(url, json=payload, timeout=timeout)
    response.raise_for_status()
    body = response.json()
    if not body.get("ok"):
        raise RuntimeError(f"Telegram API error: {body}")
    return body


def send_telegram(token: str, chat_id: str, text: str, timeout: int = 20) -> dict:
    if not chat_id:
        raise RuntimeError("TELEGRAM_CHAT_ID is not set (see .env)")
    return _call(
        token,
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=timeout,
    )


def get_me(token: str, timeout: int = 20) -> dict:
    return _call(token, "getMe", {}, timeout=timeout)
