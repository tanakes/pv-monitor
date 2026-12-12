"""Telegram command channel.

Lets you drive the monitor from your phone instead of needing shell or VNC:

    /login                      open the sign-in browser, reply with the noVNC link
    /login <email> <password>   sign in for me (message is deleted immediately)
    /otp <code>                 supply a one-time code if AWS asks for one
    /status                     what the monitor is doing
    /help                       the command list

Only the configured chat id may issue commands.

Credential handling: the message carrying the password is deleted as soon as it
is read, and the password is never logged. It lives only in memory, only for the
duration of the sign-in attempt.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable

import requests

log = logging.getLogger(__name__)

_API = "https://api.telegram.org/bot{token}/{method}"


class CommandContext:
    """What a handler is given: parsed args plus the message it came from."""

    def __init__(self, bot: "TelegramCommands", chat_id: str, message_id: int | None, args: list[str]):
        self.bot = bot
        self.chat_id = chat_id
        self.message_id = message_id
        self.args = args

    def delete_source(self) -> None:
        """Remove the triggering message (used for anything carrying a secret)."""
        if self.message_id:
            self.bot.delete_message(self.chat_id, self.message_id)


Handler = Callable[[CommandContext], str]


class TelegramCommands:
    def __init__(
        self,
        token: str,
        chat_id: str,
        handlers: dict[str, Handler],
        poll_timeout: int = 25,
    ):
        self.token = (token or "").strip()
        self.chat_id = str(chat_id or "").strip()
        self.handlers = handlers
        self.poll_timeout = poll_timeout
        self._offset: int | None = None

    def start(self) -> None:
        if not self.token or not self.chat_id:
            log.warning("telegram commands disabled: token or chat id missing")
            return
        threading.Thread(target=self._loop, name="telegram-commands", daemon=True).start()
        log.info("telegram commands: /login, /otp, /status, /help are live")

    # ------------------------------------------------------------------ #

    def _call(self, method: str, **params) -> dict:
        resp = requests.post(
            _API.format(token=self.token, method=method),
            json=params,
            timeout=self.poll_timeout + 15,
        )
        resp.raise_for_status()
        return resp.json()

    def delete_message(self, chat_id: str, message_id: int) -> None:
        try:
            self._call("deleteMessage", chat_id=chat_id, message_id=message_id)
            log.info("deleted message %s (contained credentials)", message_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not delete message %s: %s", message_id, exc)

    def _loop(self) -> None:
        try:
            self._call("deleteWebhook", drop_pending_updates=False)
        except Exception as exc:  # noqa: BLE001
            log.debug("deleteWebhook failed: %s", exc)

        # Skip the backlog so an old /login does not fire on restart.
        try:
            backlog = self._call("getUpdates", timeout=0).get("result", [])
            if backlog:
                self._offset = backlog[-1]["update_id"] + 1
                log.info("skipped %d queued telegram update(s)", len(backlog))
        except Exception as exc:  # noqa: BLE001
            log.warning("telegram bootstrap failed: %s", exc)

        while True:
            try:
                params = {"timeout": self.poll_timeout}
                if self._offset is not None:
                    params["offset"] = self._offset
                for update in self._call("getUpdates", **params).get("result", []):
                    self._offset = update["update_id"] + 1
                    self._handle(update)
            except Exception as exc:  # noqa: BLE001 - keep polling forever
                log.debug("telegram poll error: %s", exc)
                time.sleep(5)

    def _handle(self, update: dict) -> None:
        message = update.get("message") or update.get("edited_message") or {}
        chat = message.get("chat") or {}
        text = (message.get("text") or "").strip()
        if not text.startswith("/"):
            return
        chat_id = str(chat.get("id"))
        if chat_id != self.chat_id:
            log.warning("ignoring command from unauthorised chat %s", chat.get("id"))
            return

        parts = text.split()
        command = parts[0].split("@")[0].lower()
        ctx = CommandContext(self, chat_id, message.get("message_id"), parts[1:])

        handler = self.handlers.get(command)
        if handler is None:
            self._reply("Unknown command. Send /help.")
            return

        # Note: never log the args - they may contain the password.
        log.info("telegram command: %s (%d arg(s))", command, len(ctx.args))
        try:
            self._reply(handler(ctx))
        except Exception as exc:  # noqa: BLE001
            log.exception("command %s failed", command)
            self._reply(f"Command failed: {exc}")

    def _reply(self, text: str) -> None:
        try:
            self._call(
                "sendMessage",
                chat_id=self.chat_id,
                text=text,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("telegram reply failed: %s", exc)

    # Convenience for handlers that need to push an update later.
    def send(self, text: str) -> None:
        self._reply(text)