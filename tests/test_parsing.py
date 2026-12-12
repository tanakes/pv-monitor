"""Dependency-free smoke tests for the parsing layer.

Run directly:  python tests/test_parsing.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pvmon.availability import (  # noqa: E402
    NetworkRecorder,
    Slot,
    collect_slots,
    parse_date_token,
    parse_time_token,
    slots_from_network,
    slots_from_text,
    within_window,
)
from pvmon.config import AppConfig, TestCenter  # noqa: E402

CFG = AppConfig.load()
CENTERS = CFG.centers


def check(label: str, got, want) -> None:
    status = "ok  " if got == want else "FAIL"
    print(f"[{status}] {label}: got={got!r} want={want!r}")
    if got != want:
        raise SystemExit(1)


def test_dates() -> None:
    check("iso date", parse_date_token("2026-12-17").isoformat(), "2026-12-17")
    check("long date", parse_date_token("Wednesday, December 17, 2026").isoformat(), "2026-12-17")
    check("abbr date", parse_date_token("Dec 5, 2026").isoformat(), "2026-12-05")
    check("day-first", parse_date_token("17 Dec 2026").isoformat(), "2026-12-17")
    check("us numeric", parse_date_token("12/17/2026").isoformat(), "2026-12-17")
    check("no date", parse_date_token("no date here"), None)


def test_times() -> None:
    check("24h", parse_time_token("09:30"), "09:30")
    check("pm", parse_time_token("2:00 PM"), "14:00")
    check("noon", parse_time_token("12:00 PM"), "12:00")
    check("midnight", parse_time_token("12:00 AM"), "00:00")
    check("late", parse_time_token("23:45"), "23:45")
    check("no time", parse_time_token("nothing"), None)


def test_network_scan() -> None:
    payload = [
        {
            "testCenter": "BAS University",
            "appointments": [
                {"startDate": "2026-12-17", "startTime": "09:00"},
                {"startDate": "2026-12-18", "startTime": "14:30"},
            ],
        }
    ]
    record = NetworkRecorder.__new__(NetworkRecorder)
    record.records = []
    from pvmon.availability import JsonRecord

    record.records = [JsonRecord(url="https://x/availability", status=200, body=payload)]
    slots = slots_from_network(record.records, CENTERS)
    keys = sorted(s.key for s in slots)
    check("network keys", keys, ["BAS|2026-12-17|09:00", "BAS|2026-12-18|14:30"])
    check("network center", slots[0].center_name, "BAS University")


def test_text_scan() -> None:
    text = (
        "Noventiq Services LLP\n"
        "Wednesday, December 17, 2026\n"
        "09:00\n"
        "11:00\n"
        "13:30\n"
    )
    slots = slots_from_text(text, CENTERS)
    check(
        "text keys",
        sorted(s.key for s in slots),
        ["NOVENTIQ|2026-12-17|09:00", "NOVENTIQ|2026-12-17|11:00", "NOVENTIQ|2026-12-17|13:30"],
    )


def test_window() -> None:
    inside = Slot("BAS", "BAS University", "", "2026-12-20", "09:00")
    outside = Slot("BAS", "BAS University", "", "2027-01-05", "09:00")
    check("inside window", within_window(inside, CFG), True)
    check("outside window", within_window(outside, CFG), False)


def test_center_matching() -> None:
    matches = [c.id for c in CENTERS if c.matches("High Tech for Human")]
    check("center by name", matches, ["HTH"])
    postal = [c.id for c in CENTERS if c.matches("somewhere in 050060, Kazakhstan")]
    check("center by postal", postal, ["ASIASOFT"])


def test_env_overrides() -> None:
    import os

    os.environ["PV_HEADLESS"] = "1"
    os.environ["PV_STATE_DIR"] = "/data/state"
    os.environ["PV_INTERVAL_SECONDS"] = "123"
    try:
        cfg = AppConfig.load()
        check("env headless", cfg.monitor.headless, True)
        check("env interval", cfg.monitor.interval_seconds, 123)
        check("env state dir", str(cfg.state_dir).replace("\\", "/"), "/data/state")
    finally:
        for key in ("PV_HEADLESS", "PV_STATE_DIR", "PV_INTERVAL_SECONDS"):
            os.environ.pop(key, None)


def test_telegram_command_dispatch() -> None:
    from pvmon.commands import TelegramCommands

    replies: list[str] = []
    deleted: list[int] = []
    seen_args: list[list[str]] = []

    def login(ctx):
        seen_args.append(list(ctx.args))
        if ctx.args:
            ctx.delete_source()  # credential-bearing: must be deleted
        return "signing in"

    def status_cmd(ctx):
        return "status-ok"

    bot = TelegramCommands("dummy-token", "111", {"/login": login, "/status": status_cmd})
    bot._reply = lambda text: replies.append(text)
    bot.delete_message = lambda chat_id, message_id: deleted.append(message_id)

    bot._handle({"update_id": 1, "message": {"message_id": 10, "chat": {"id": 111}, "text": "/login"}})
    check("dispatch /login", replies[-1], "signing in")
    check("no delete when no credentials", deleted, [])

    bot._handle({"update_id": 2, "message": {"message_id": 11, "chat": {"id": 111},
                                            "text": "/login me@example.com hunter2"}})
    check("credentials parsed", seen_args[-1], ["me@example.com", "hunter2"])
    check("credential message deleted", deleted, [11])
    check("password never echoed back", "hunter2" in replies[-1], False)

    before = len(replies)
    bot._handle({"update_id": 3, "message": {"message_id": 12, "chat": {"id": 111},
                                            "text": "/status@zecheysdubot"}})
    check("dispatch /status with @bot suffix", replies[-1], "status-ok")

    before = len(replies)
    bot._handle({"update_id": 4, "message": {"message_id": 13, "chat": {"id": 999}, "text": "/login"}})
    check("ignores unauthorised chat", len(replies), before)

    before = len(replies)
    bot._handle({"update_id": 5, "message": {"message_id": 14, "chat": {"id": 111}, "text": "hello"}})
    check("ignores non-commands", len(replies), before)

    bot._handle({"update_id": 6, "message": {"message_id": 15, "chat": {"id": 111}, "text": "/nope"}})
    check("unknown command replies", "Unknown" in replies[-1], True)


def test_signin_outcome_classification() -> None:
    from run import _classify_signin_outcome

    class FakePage:
        def __init__(self, url: str, text: str = ""):
            self.url = url
            self._text = text

        def inner_text(self, _selector: str) -> str:
            return self._text

    check("google handoff",
          _classify_signin_outcome(FakePage("https://accounts.google.com/o/oauth2/v2/auth")), "google")
    check("amazon handoff",
          _classify_signin_outcome(FakePage("https://www.amazon.com/ap/signin")), "amazon")
    check("unknown account",
          _classify_signin_outcome(FakePage("https://login.us-east-1.auth.skillbuilder.aws/login",
                                            "We couldn't find an account")), "no_account")
    check("bad password",
          _classify_signin_outcome(FakePage("https://login.us-east-1.auth.skillbuilder.aws/login",
                                            "Your password is incorrect")), "bad_password")
    check("normal password step",
          _classify_signin_outcome(FakePage("https://login.us-east-1.auth.skillbuilder.aws/login",
                                            "Enter your password")), "ok")


def main() -> None:
    test_dates()
    test_times()
    test_network_scan()
    test_text_scan()
    test_window()
    test_center_matching()
    test_env_overrides()
    test_telegram_command_dispatch()
    test_signin_outcome_classification()
    print("\nall parsing tests passed")


if __name__ == "__main__":
    main()
