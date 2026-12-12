#!/usr/bin/env python3
"""Pearson VUE CLF-C02 seat-availability monitor.

Modes
-----
bootstrap     Open a headed browser so you can log in once and reach the seat
              availability page. Saves the page URL + dumps what was rendered.
dump          Run a single check and save every JSON payload + the DOM, so the
              parser can be tuned against real data.
once          Run a single check, print findings, and notify on new slots.
watch         Loop forever, checking on an interval (+ jitter) and notifying.
test-telegram Send a test message to confirm your bot credentials.

Typical first run:
    python run.py test-telegram
    python run.py bootstrap
    python run.py dump
    python run.py watch
"""

from __future__ import annotations

import argparse
import logging
import random
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from pvmon.availability import (
    NetworkRecorder,
    Slot,
    collect_slots,
    save_network_dump,
    within_window,
)
from pvmon.browser import browser_context, first_page
from pvmon.config import AppConfig, ROOT
from pvmon.notifier import esc, get_me, send_telegram
from pvmon.state import SeenStore, read_json, write_json

log = logging.getLogger("pvmon")

SESSION_DEAD_MARKERS = (
    "session has been inactivated",
    "your session has expired",
    "please close your browser and start over",
    "your browser does not meet our security requirements",
)

LOGIN_WALL_MARKERS = (
    "username",
    "password",
    "sign in",
    "log in",
)


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    try:
        (ROOT / "logs").mkdir(exist_ok=True)
        handlers.append(logging.FileHandler(ROOT / "logs" / "pvmon.log", encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def session_file(cfg: AppConfig) -> Path:
    return cfg.state_dir / "session.json"


def needs_login_file(cfg: AppConfig) -> Path:
    return cfg.state_dir / "NEEDS_LOGIN"


def login_required(cfg: AppConfig) -> bool:
    """True when there is no usable logged-in session yet.

    While this is true ``watch`` idles *without* launching a browser, which frees
    the Chromium profile lock so ``bootstrap`` can grab it for the login.
    """
    if needs_login_file(cfg).exists():
        return True
    return not session_file(cfg).exists()


def load_resume_url(cfg: AppConfig) -> str:
    return read_json(session_file(cfg), {}).get("resume_url") or cfg.start_url


def page_text(page) -> str:
    try:
        return page.inner_text("body")
    except Exception:  # noqa: BLE001
        return ""


def session_looks_dead(text: str) -> bool:
    haystack = (text or "").lower()
    if any(marker in haystack for marker in SESSION_DEAD_MARKERS):
        return True
    # A login wall means we lost the authenticated session.
    login_signals = sum(1 for marker in LOGIN_WALL_MARKERS if marker in haystack)
    return login_signals >= 2 and len(haystack) < 4000


def apply_step(page, step) -> None:
    action = step.action.lower()
    log.debug("replay step: %s %s %s", action, step.target, step.value)
    if action == "goto":
        page.goto(step.target, wait_until="domcontentloaded", timeout=step.timeout_ms)
    elif action == "click":
        page.click(step.target, timeout=step.timeout_ms)
    elif action == "fill":
        page.fill(step.target, step.value, timeout=step.timeout_ms)
    elif action == "press":
        page.press(step.target, step.value, timeout=step.timeout_ms)
    elif action == "wait_for":
        page.wait_for_selector(step.target, timeout=step.timeout_ms)
    elif action == "sleep":
        page.wait_for_timeout(int(step.value or step.timeout_ms))
    else:
        raise ValueError(f"unknown replay action: {step.action!r}")


def dump_artifacts(cfg: AppConfig, page, recorder) -> None:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = cfg.debug_dir / stamp
    target.mkdir(parents=True, exist_ok=True)
    try:
        (target / "page.html").write_text(page.content(), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        log.warning("could not save page.html: %s", exc)
    try:
        page.screenshot(path=str(target / "page.png"), full_page=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("could not save screenshot: %s", exc)
    count = save_network_dump(recorder.records, target / "network")
    (target / "url.txt").write_text(page.url, encoding="utf-8")
    log.info("dumped %d JSON payload(s) to %s", count, target)


# --------------------------------------------------------------------------- #
# Core check
# --------------------------------------------------------------------------- #


def run_check(cfg: AppConfig, *, dump: bool = False, wait_extra_ms: int = 3000) -> tuple[list[Slot], bool]:
    """Open the saved availability page, parse slots.

    Returns ``(in_window_slots, session_alive)``.
    """
    cfg.ensure_dirs()
    resume_url = load_resume_url(cfg)
    log.info("opening %s", resume_url)

    with browser_context(cfg.profile_dir, headless=cfg.monitor.headless) as context:
        page = first_page(context)
        page.set_default_timeout(cfg.monitor.page_timeout_ms)
        recorder = NetworkRecorder(page)

        page.goto(resume_url, wait_until="domcontentloaded", timeout=cfg.monitor.page_timeout_ms)
        for step in cfg.replay_steps:
            apply_step(page, step)

        if cfg.selectors.ready_probe:
            try:
                page.wait_for_selector(cfg.selectors.ready_probe, timeout=cfg.monitor.page_timeout_ms)
            except Exception:  # noqa: BLE001
                log.warning("ready probe never appeared: %s", cfg.selectors.ready_probe)

        page.wait_for_timeout(wait_extra_ms)
        # Give a slow SPA a chance to fire its availability XHR.
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:  # noqa: BLE001
            pass

        text = page_text(page)
        alive = not session_looks_dead(text)

        if dump:
            dump_artifacts(cfg, page, recorder)

        if not alive:
            log.warning("session looks dead / login wall detected")
            try:
                needs_login_file(cfg).touch()
            except OSError:
                pass
            return [], False

        slots = collect_slots(page, recorder, cfg)
        in_window = [slot for slot in slots if within_window(slot, cfg)]
        log.info(
            "parsed %d candidate slot(s), %d inside %s..%s",
            len(slots),
            len(in_window),
            cfg.date_from,
            cfg.date_to,
        )
        return in_window, True


# --------------------------------------------------------------------------- #
# Notifications
# --------------------------------------------------------------------------- #


def format_message(cfg: AppConfig, slots: list[Slot]) -> str:
    lines = [
        f"🟢 <b>{esc(cfg.exam_label)}</b> — {len(slots)} new appointment slot(s)",
        "",
    ]
    for slot in slots:
        lines.append(f"<b>{esc(slot.center_name)}</b>")
        if slot.address:
            lines.append(f"📍 {esc(slot.address)}")
        lines.append(f"🗓 <b>{esc(slot.date)}</b>   🕐 <b>{esc(slot.time)}</b>")
        lines.append("")
    lines.append(f"<i>window {esc(cfg.date_from)} → {esc(cfg.date_to)} · {esc(now_iso())}</i>")
    return "\n".join(lines).rstrip()


def notify_new_slots(cfg: AppConfig, slots: list[Slot]) -> list[Slot]:
    store = SeenStore(cfg.state_dir / "seen.json")
    new_keys = set(store.filter_new(slot.key for slot in slots))
    new_slots = [slot for slot in slots if slot.key in new_keys]
    if not new_slots:
        log.info("no new slots since last check")
        return []
    new_slots.sort(key=lambda s: (s.date, s.time, s.center_name))
    try:
        send_telegram(cfg.telegram_token, cfg.telegram_chat_id, format_message(cfg, new_slots))
        log.info("sent Telegram alert for %d slot(s)", len(new_slots))
    except Exception as exc:  # noqa: BLE001 - never lose the finding to a notify bug
        log.error("Telegram send failed: %s", exc)
    store.add(new_keys)
    return new_slots


def notify_plain(cfg: AppConfig, message: str) -> None:
    try:
        send_telegram(cfg.telegram_token, cfg.telegram_chat_id, message)
    except Exception as exc:  # noqa: BLE001
        log.error("Telegram send failed: %s", exc)


# --------------------------------------------------------------------------- #
# Modes
# --------------------------------------------------------------------------- #


def mode_bootstrap(cfg: AppConfig) -> int:
    cfg.ensure_dirs()
    with browser_context(cfg.profile_dir, headless=False) as context:
        page = first_page(context)
        recorder = NetworkRecorder(page)
        log.info("opening start URL: %s", cfg.start_url)
        page.goto(cfg.start_url, wait_until="domcontentloaded", timeout=cfg.monitor.page_timeout_ms)

        print(
            "\n"
            "================================================================\n"
            " BOOTSTRAP\n"
            "----------------------------------------------------------------\n"
            " A Chrome window is open at Pearson VUE.\n"
            " 1. Log in with your Pearson VUE / AWS account.\n"
            " 2. Navigate to the CLF-C02 seat-availability page for Almaty\n"
            "    (proximity search -> pick a test centre -> Show appointments).\n"
            " 3. Come back to THIS terminal and press Enter.\n"
            "================================================================\n"
        )
        input("Press Enter once the seat-availability page is on screen... ")

        resume_url = page.url
        write_json(session_file(cfg), {"resume_url": resume_url, "saved_at": now_iso()})
        needs_login_file(cfg).unlink(missing_ok=True)
        try:
            context.storage_state(path=str(cfg.state_dir / "storage_state.json"))
        except Exception as exc:  # noqa: BLE001
            log.warning("could not save storage_state.json: %s", exc)
        dump_artifacts(cfg, page, recorder)

        log.info("saved resume URL: %s", resume_url)
        print(f"\nSaved. Resume URL:\n  {resume_url}\n")
    return 0


def mode_dump(cfg: AppConfig) -> int:
    slots, alive = run_check(cfg, dump=True)
    print(f"\nsession alive: {alive}")
    if not slots:
        print("No in-window slots parsed. Open debug/<timestamp>/ and inspect:")
        print("  - network/*.json  -> the real availability payload")
        print("  - page.html/.png  -> the rendered DOM")
        print("Then tune config.json (selectors) or tell me what you found.")
        return 0
    print(f"\n{len(slots)} slot(s) inside {cfg.date_from}..{cfg.date_to}:")
    for slot in sorted(slots, key=lambda s: (s.date, s.time)):
        print(f"  {slot.center_name:45s} {slot.date} {slot.time}  [{slot.source}]")
    return 0


def mode_once(cfg: AppConfig) -> int:
    slots, alive = run_check(cfg)
    if not alive:
        notify_plain(
            cfg,
            "⚠️ <b>Pearson VUE session expired.</b>\n"
            "Run <code>python run.py bootstrap</code> to log in again.",
        )
        return 2
    if not slots:
        print("No appointments in window.")
        return 0
    for slot in sorted(slots, key=lambda s: (s.date, s.time)):
        print(f"  {slot.center_name:45s} {slot.date} {slot.time}")
    notify_new_slots(cfg, slots)
    return 0


def mode_watch(cfg: AppConfig) -> int:
    interval = max(60, cfg.monitor.interval_seconds)
    jitter = max(0, cfg.monitor.jitter_seconds)
    log.info(
        "watching %s for %s, every ~%ds (+/-%ds). Ctrl-C to stop.",
        cfg.exam_code,
        ", ".join(c.id for c in cfg.centers),
        interval,
        jitter,
    )
    while True:
        try:
            if login_required(cfg):
                log.warning(
                    "no logged-in session yet - log in via bootstrap, idling 60s"
                )
                time.sleep(60)
                continue

            slots, alive = run_check(cfg)
            if not alive:
                log.warning("session expired - re-login needed; idling until bootstrap")
                notify_plain(
                    cfg,
                    "⚠️ <b>Pearson VUE session expired.</b>\n"
                    "Open the monitor's noVNC page and run "
                    "<code>python run.py bootstrap</code> to log in again.",
                )
            else:
                notify_new_slots(cfg, slots)
        except KeyboardInterrupt:
            log.info("stopped by user")
            return 0
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            log.exception("check failed: %s", exc)

        delay = interval + random.randint(-jitter, jitter)
        log.info("sleeping %ds", delay)
        time.sleep(max(30, delay))


def mode_test_telegram(cfg: AppConfig) -> int:
    if not cfg.telegram_token or not cfg.telegram_chat_id:
        print("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env first.")
        return 1
    me = get_me(cfg.telegram_token)
    log.info("bot: @%s", me["result"].get("username"))
    send_telegram(
        cfg.telegram_token,
        cfg.telegram_chat_id,
        f"✅ <b>{esc(cfg.exam_label)}</b> monitor is wired up and can reach this chat.",
    )
    print("Test message sent.")
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Pearson VUE CLF-C02 seat monitor")
    parser.add_argument(
        "mode",
        choices=["bootstrap", "dump", "once", "watch", "test-telegram"],
        help="what to do",
    )
    parser.add_argument("--config", type=Path, default=None, help="path to config.json")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.verbose)
    cfg = AppConfig.load(args.config)

    mode = args.mode
    if mode == "bootstrap":
        return mode_bootstrap(cfg)
    if mode == "dump":
        return mode_dump(cfg)
    if mode == "once":
        return mode_once(cfg)
    if mode == "watch":
        return mode_watch(cfg)
    if mode == "test-telegram":
        return mode_test_telegram(cfg)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
