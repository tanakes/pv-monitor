#!/usr/bin/env python3
"""Pearson VUE CLF-C02 seat-availability monitor.

Modes
-----
serve         Unattended (Render). Opens the browser when a login is needed,
              waits for you via noVNC, polls, notifies, and pings itself so the
              free instance does not spin down.
watch         Poll loop without the login-wait / keepalive (local use).
bootstrap     Open a headed browser for a manual login, press Enter when done.
once          Run a single check and notify on new slots.
dump          Single check; saves every JSON payload + the DOM for parser tuning.
test-telegram Send a test message to confirm bot credentials.
upload-session Push a locally-created session to Render's Key Value store.
"""

from __future__ import annotations

import argparse
import logging
import os
import random
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from pvmon import remote_state
from pvmon.commands import TelegramCommands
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
    "does not meet our security requirements",
)

LOGIN_WALL_MARKERS = ("username", "password", "sign in", "log in")

# Present on the scheduling pages, absent on the login / block pages. Used to
# decide that a human has finished logging in.
LOGGED_IN_MARKERS = ("test center", "test centre", "clf-c02", "cloud practitioner")

KEEPALIVE_INTERVAL_SECONDS = 300
LOGIN_WAIT_SECONDS = 3600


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
    logging.getLogger("websockets").setLevel(logging.WARNING)


# --------------------------------------------------------------------------- #
# Paths / state
# --------------------------------------------------------------------------- #


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def session_file(cfg: AppConfig) -> Path:
    return cfg.state_dir / "session.json"


def state_file(cfg: AppConfig) -> Path:
    return cfg.state_dir / "storage_state.json"


def needs_login_file(cfg: AppConfig) -> Path:
    return cfg.state_dir / "NEEDS_LOGIN"


def browser_kwargs(cfg: AppConfig) -> dict:
    """Args for :func:`browser_context`, choosing the persistence strategy."""
    return {
        "profile_dir": cfg.profile_dir,
        "headless": cfg.monitor.headless,
        "state_path": state_file(cfg) if remote_state.enabled() else None,
    }


def login_required(cfg: AppConfig) -> bool:
    """True when there is no usable session. While true we do not want to hold
    a Chromium profile lock, so the login can always be performed."""
    if needs_login_file(cfg).exists():
        return True
    return not session_file(cfg).exists()


def sync_down(cfg: AppConfig) -> None:
    if remote_state.pull(cfg):
        needs_login_file(cfg).unlink(missing_ok=True)


def sync_up(cfg: AppConfig) -> None:
    remote_state.push(cfg)


def mark_needs_login(cfg: AppConfig) -> None:
    try:
        needs_login_file(cfg).touch()
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Page helpers
# --------------------------------------------------------------------------- #


def page_text(page) -> str:
    try:
        return page.inner_text("body")
    except Exception:  # noqa: BLE001
        return ""


def session_looks_dead(text: str) -> bool:
    haystack = (text or "").lower()
    if any(marker in haystack for marker in SESSION_DEAD_MARKERS):
        return True
    login_signals = sum(1 for marker in LOGIN_WALL_MARKERS if marker in haystack)
    return login_signals >= 2 and len(haystack) < 4000


def looks_logged_in(page) -> bool:
    text = page_text(page)
    if session_looks_dead(text):
        return False
    haystack = text.lower()
    return any(marker in haystack for marker in LOGGED_IN_MARKERS)


def log_probe(page) -> None:
    """Log what Pearson VUE actually served - the key diagnostic."""
    try:
        text = page_text(page)
        log.info("page title=%r url=%s", page.title(), page.url)
        log.info("page text sample: %r", text[:300])
        try:
            count = page.eval_on_selector_all(
                "input, button",
                "els => els.filter(e => e.offsetWidth || e.offsetHeight).length",
            )
            log.info("visible inputs/buttons: %s", count)
        except Exception:  # noqa: BLE001
            pass
        if "does not meet our security requirements" in text.lower():
            log.error(
                "AKAMAI BLOCK: this host's IP is rejected by Pearson VUE. "
                "Set PV_PROXY_URL to a residential proxy to work around it."
            )
    except Exception as exc:  # noqa: BLE001
        log.debug("probe failed: %s", exc)


def apply_step(page, step) -> None:
    action = step.action.lower()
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
    """Open the saved availability page and parse slots.

    Returns ``(in_window_slots, session_alive)``.
    """
    cfg.ensure_dirs()
    resume_url = read_json(session_file(cfg), {}).get("resume_url") or cfg.start_url
    log.info("opening %s", resume_url)

    with browser_context(**browser_kwargs(cfg)) as context:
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
            log_probe(page)
            mark_needs_login(cfg)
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
        if in_window:
            log.info("slots: %s", sorted(slot.key for slot in in_window)[:15])
        else:
            # Free tier has no shell, so the Render log is the debug channel.
            log.info("no in-window slots; page sample: %r", text[:500])
        return in_window, True


class CredentialBox:
    """Thread-safe hand-off of credentials from the Telegram thread to the
    browser thread. Playwright objects may only be touched from one thread, so
    the command thread deposits here and the loop thread consumes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._email: str | None = None
        self._password: str | None = None
        self._otp: str | None = None
        self._provider: str = "auto"

    def put(self, email: str, password: str, provider: str = "auto") -> None:
        with self._lock:
            self._email, self._password, self._provider = email, password, provider

    def take(self) -> tuple[str | None, str | None, str]:
        with self._lock:
            pair = (self._email, self._password, self._provider)
            self._email = self._password = None
            self._provider = "auto"
            return pair

    def has_credentials(self) -> bool:
        with self._lock:
            return bool(self._email)

    def put_otp(self, code: str) -> None:
        with self._lock:
            self._otp = code

    def take_otp(self) -> str | None:
        with self._lock:
            code = self._otp
            self._otp = None
            return code

    def clear(self) -> None:
        with self._lock:
            self._email = self._password = self._otp = None
            self._provider = "auto"


def _still_on_signin(page) -> bool:
    try:
        if "skillbuilder.aws" in (page.url or "").lower():
            return True
        text = page_text(page).lower()
        return "sign in or create account" in text or "email address" in text
    except Exception:  # noqa: BLE001
        return True


def _find_visible(page, selectors: list[str]) -> str | None:
    for selector in selectors:
        try:
            element = page.query_selector(selector)
            if element and element.is_visible():
                return selector
        except Exception:  # noqa: BLE001
            continue
    return None


def _click_submit(page) -> None:
    for selector in ('button:has-text("Continue")', "button[type=submit]", "input[type=submit]"):
        try:
            page.click(selector, timeout=5000)
            return
        except Exception:  # noqa: BLE001
            continue
    raise RuntimeError("no submit button found")


_OUTCOME_MESSAGES = {
    "no_account": "AWS can't find that email — you probably sign in with Google/Amazon instead",
    "bad_password": "AWS rejected the password",
    "google": "AWS handed off to Google sign-in — email+password won't work for this account",
    "amazon": "AWS handed off to Amazon sign-in — email+password won't work for this account",
}


def _classify_signin_outcome(page) -> str:
    """Best-effort read of what the sign-in page did after submitting the email."""
    try:
        url = (page.url or "").lower()
        if "accounts.google.com" in url or "google.com/o/oauth" in url:
            return "google"
        if "amazon.com" in url and ("signin" in url or "ap" in url.split("/")[2:3]):
            return "amazon"

        text = page_text(page).lower()
        if any(p in text for p in ("couldn't find", "could not find", "no account found",
                                   "isn't registered", "not associated")):
            return "no_account"
        if any(p in text for p in ("incorrect password", "wrong password",
                                   "password is incorrect", "invalid password")):
            return "bad_password"
        return "ok"
    except Exception:  # noqa: BLE001
        return "ok"


def _has_google_button(page) -> bool:
    for selector in ('button:has-text("Google")', 'a:has-text("Google")', '[aria-label*="Google" i]'):
        try:
            element = page.query_selector(selector)
            if element and element.is_visible():
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _google_next(page, element_id: str) -> None:
    for selector in (f"#{element_id}", f"#{element_id} button", 'button:has-text("Next")'):
        try:
            page.click(selector, timeout=4000)
            return
        except Exception:  # noqa: BLE001
            continue
    raise RuntimeError("Google 'Next' button not found")


def attempt_google_login(page, email: str, password: str, creds: CredentialBox, notify) -> str:
    """Drive the 'Continue with Google' path (a Google account, not a Builder ID).

    Google may answer with a verification challenge instead of letting the
    session through. That is expected from a datacenter IP; we prompt the user to
    approve it on their phone (the browser simply waits) or send /otp.
    """
    if not _has_google_button(page):
        return "no 'Continue with Google' button on the page"
    try:
        page.click('button:has-text("Google")', timeout=6000)
    except Exception:  # noqa: BLE001
        return "could not click 'Continue with Google'"
    log.info("google step: clicked Continue with Google")
    page.wait_for_timeout(4000)

    try:
        page.wait_for_selector('input[type="email"]', timeout=30000, state="visible")
    except Exception:  # noqa: BLE001
        return "Google sign-in form did not appear"

    log.info("google step: email")
    page.fill('input[type="email"]', email)
    _google_next(page, "identifierNext")
    page.wait_for_timeout(4000)

    if _find_visible(page, ['input[type="password"]']):
        log.info("google step: password")
        page.fill('input[type="password"]', password)
        _google_next(page, "passwordNext")
        page.wait_for_timeout(5000)
    else:
        outcome = _classify_signin_outcome(page)
        if outcome != "ok":
            return _OUTCOME_MESSAGES.get(outcome, outcome)

    deadline = time.monotonic() + 150
    prompted = False
    while time.monotonic() < deadline:
        if "accounts.google.com" not in (page.url or "").lower():
            log.info("google step: left Google for %s", page.url)
            return "ok"

        text = page_text(page).lower()
        if any(p in text for p in ("wrong password", "couldn't find your google account",
                                   "enter a valid email", "try again")):
            return "Google rejected the email or password"

        code = creds.take_otp()
        if code:
            for selector in ('input[type="tel"]', 'input[name="tot"]', 'input[type="text"]'):
                try:
                    page.fill(selector, code)
                    _google_next(page, "idvPreregisteredPhoneNext")
                    break
                except Exception:  # noqa: BLE001
                    continue
            continue

        if not prompted and any(p in text for p in (
                "verify it's you", "2-step", "tap yes", "check your phone",
                "enter the code", "verify your identity", "check your google")):
            notify("📱 Google wants verification.\nApprove the prompt on your phone, "
                   "or reply <code>/otp 123456</code>")
            prompted = True
        page.wait_for_timeout(5000)

    return "Google sign-in timed out"


def attempt_login(page, creds: CredentialBox, notify) -> str:
    """Sign in. Returns a short status; never logs or returns secrets."""
    email, password, provider = creds.take()
    if not email or password is None:
        return "no credentials"

    try:
        if provider in ("google", "gmail"):
            notify("🔐 Trying Google sign-in…")
            return attempt_google_login(page, email, password, creds, notify)

        email_sel = _find_visible(page, ['input[type="email"]', 'input[name="email"]',
                                         'input[autocomplete="username"]'])
        if email_sel is None:
            page.wait_for_selector('input[type="email"]', timeout=30000, state="visible")
            email_sel = 'input[type="email"]'

        log.info("login step: email")
        page.fill(email_sel, email)
        _click_submit(page)
        page.wait_for_timeout(4000)

        outcome = _classify_signin_outcome(page)
        if outcome != "ok":
            log.info("sign-in outcome after email: %s", outcome)
            if outcome == "no_account" and _has_google_button(page):
                notify("↪️ No AWS email account — trying Google sign-in instead.")
                return attempt_google_login(page, email, password, creds, notify)
            return _OUTCOME_MESSAGES.get(outcome, outcome)

        password_sel = _find_visible(page, ['input[type="password"]'])
        if password_sel is None:
            try:
                page.wait_for_selector('input[type="password"]', timeout=20000, state="visible")
                password_sel = 'input[type="password"]'
            except Exception:  # noqa: BLE001
                password_sel = None

        if password_sel:
            log.info("login step: password")
            page.fill(password_sel, password)
            _click_submit(page)
            page.wait_for_timeout(3000)
        else:
            log.info("login step: no password field")

        deadline = time.monotonic() + 90
        prompted = False
        while time.monotonic() < deadline:
            if not _still_on_signin(page):
                log.info("login step: redirected away from sign-in")
                return "ok"

            if _find_visible(page, ['input[type="password"]']) is None:
                text = page_text(page).lower()
                if any(p in text for p in ("incorrect", "wrong password", "try again")):
                    return "AWS rejected the password"

            otp_sel = _find_visible(page, [
                'input[autocomplete="one-time-code"]',
                'input[name*="otp" i]',
                'input[inputmode="numeric"]',
                'input[name*="code" i]',
            ])
            if otp_sel:
                code = creds.take_otp()
                if code:
                    log.info("login step: otp submitted")
                    page.fill(otp_sel, code)
                    _click_submit(page)
                    page.wait_for_timeout(3000)
                    continue
                if not prompted:
                    notify("🔑 AWS wants a one-time code.\nReply <code>/otp 123456</code>")
                    prompted = True
            page.wait_for_timeout(5000)

        excerpt = " ".join(page_text(page).split())[:160]
        log.info("sign-in stuck on page: %r", excerpt)
        return f"timed out — page says: {excerpt}" if excerpt else "timed out — still on the sign-in page"
    except Exception as exc:  # noqa: BLE001
        log.warning("attempt_login failed: %s", exc)
        return f"failed ({exc.__class__.__name__})"
    finally:
        creds.clear()


def wait_for_login(
    cfg: AppConfig,
    timeout_seconds: int = LOGIN_WAIT_SECONDS,
    creds: CredentialBox | None = None,
) -> bool:
    """Open the sign-in page and wait until a session exists.

    A session can arrive two ways: a human signing in through noVNC, or
    credentials deposited by ``/login`` being filled in automatically.
    """
    log.info("opening sign-in; waiting for login (noVNC or /login credentials)")
    deadline = time.monotonic() + timeout_seconds
    try:
        with browser_context(**browser_kwargs(cfg)) as context:
            page = first_page(context)
            page.set_default_timeout(cfg.monitor.page_timeout_ms)
            try:
                page.goto(cfg.start_url, wait_until="domcontentloaded", timeout=cfg.monitor.page_timeout_ms)
            except Exception as exc:  # noqa: BLE001
                log.warning("could not open start URL: %s", exc)
                return False

            probed_at = 0.0
            while time.monotonic() < deadline:
                if looks_logged_in(page):
                    resume_url = page.url
                    write_json(session_file(cfg), {"resume_url": resume_url, "saved_at": now_iso()})
                    needs_login_file(cfg).unlink(missing_ok=True)
                    sync_up(cfg)
                    log.info("login detected - resume URL: %s", resume_url)
                    return True

                if creds is not None and creds.has_credentials():
                    log.info("credentials received via telegram")
                    notify_plain(cfg, "🔐 Signing in with the credentials you sent…")
                    status = attempt_login(page, creds, lambda text: notify_plain(cfg, text))
                    log.info("sign-in result: %s", status)
                    if status != "ok":
                        notify_plain(cfg, f"⚠️ Sign-in: {esc(status)}")
                    continue

                if time.monotonic() - probed_at >= 60:
                    log_probe(page)
                    probed_at = time.monotonic()
                page.wait_for_timeout(10000)
    finally:
        if creds is not None:
            creds.clear()
    log.warning("login wait timed out after %ds", timeout_seconds)
    return False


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
# Keepalive
# --------------------------------------------------------------------------- #


def start_keepalive() -> None:
    """Ping our own public URL so the free instance is not spun down for idleness."""
    base = os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    if not base:
        return
    target = base.rstrip("/") + "/vnc.html"

    def loop() -> None:
        import requests

        while True:
            time.sleep(KEEPALIVE_INTERVAL_SECONDS)
            try:
                requests.get(target, timeout=20)
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=loop, name="keepalive", daemon=True).start()
    log.info("keepalive: pinging %s every %ds", target, KEEPALIVE_INTERVAL_SECONDS)


# --------------------------------------------------------------------------- #
# Modes
# --------------------------------------------------------------------------- #


def vnc_url() -> str:
    """The noVNC link to hand out, tuned for a phone screen.

    ``compression``/``quality`` trade image fidelity for far less data on the
    wire, which matters a lot on a mobile connection to a weak instance.
    """
    base = os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    if not base:
        return ""
    return (
        f"{base}/vnc_lite.html"
        "?resize=scale&autoconnect=1&compression=9&quality=5"
    )


def mode_serve(cfg: AppConfig) -> int:
    """Unattended mode for Render: telegram control + login-wait + polling."""
    cfg.ensure_dirs()
    start_keepalive()

    status = {"session": "starting", "last_check": "-", "slots": 0}
    force_login = threading.Event()
    wake = threading.Event()

    creds = CredentialBox()

    def do_login(ctx) -> str:
        args = list(ctx.args)
        provider = "auto"
        if args and args[0].lower() in ("google", "gmail", "amazon", "apple", "github"):
            provider = args.pop(0).lower()

        if len(args) >= 2:
            email = args[0]
            password = " ".join(args[1:])
            ctx.delete_source()  # remove the password from chat history
            creds.put(email, password, provider)
            force_login.set()
            wake.set()
            label = "Google" if provider in ("google", "gmail") else "AWS"
            return (
                f"🔐 Signing in via {label} now — your message is deleted.\n"
                "If a one-time code is needed I'll prompt you."
            )

        force_login.set()
        wake.set()
        link = vnc_url() or "(no public URL configured)"
        return (
            "🔐 <b>Opening the sign-in browser.</b>\n\n"
            f"Open on your phone:\n{esc(link)}\n\n"
            "Or send <code>/login email password</code> (AWS account) or "
            "<code>/login google email password</code> (Google account)."
        )

    def do_otp(ctx) -> str:
        if not ctx.args:
            return "Usage: <code>/otp 123456</code>"
        ctx.delete_source()
        creds.put_otp(ctx.args[0].strip())
        return "🔑 Code received (message deleted). Submitting…"

    def do_status(ctx) -> str:
        return (
            f"<b>{esc(cfg.exam_label)}</b>\n"
            f"session: <b>{esc(status['session'])}</b>\n"
            f"session store: {esc(remote_state.backend())}\n"
            f"last check: {esc(status['last_check'])}\n"
            f"slots in window: <b>{status['slots']}</b>\n"
            f"window: {esc(cfg.date_from)} → {esc(cfg.date_to)}"
        )

    def do_help(ctx) -> str:
        return (
            "<b>Commands</b>\n"
            "/login — open the sign-in browser\n"
            "/login email password — sign in via AWS (message deleted)\n"
            "/login google email password — sign in via Google (message deleted)\n"
            "/otp 123456 — supply a one-time code\n"
            "/status — what the monitor is doing\n"
            "/help — this list"
        )

    TelegramCommands(
        cfg.telegram_token,
        cfg.telegram_chat_id,
        {
            "/login": do_login,
            "/otp": do_otp,
            "/status": do_status,
            "/help": do_help,
            "/start": do_help,
        },
    ).start()

    interval = max(120, cfg.monitor.interval_seconds)
    jitter = max(0, cfg.monitor.jitter_seconds)
    greeted = False
    log.info("serve loop started (every ~%ds, session-store=%s)",
             interval, remote_state.backend())

    while True:
        try:
            # A /login from the phone always wins, even with a stored session.
            if force_login.is_set():
                force_login.clear()
                status["session"] = "logging in"
                wait_for_login(cfg, creds=creds)
                continue

            sync_down(cfg)
            if login_required(cfg):
                status["session"] = "not logged in"
                wait_for_login(cfg, creds=creds)
                continue

            slots, alive = run_check(cfg)
            status["last_check"] = now_iso()
            if not alive:
                status["session"] = "expired"
                status["slots"] = 0
                log.warning("session expired - reopening for login")
                notify_plain(
                    cfg,
                    "⚠️ <b>Session expired.</b>\n"
                    "Send <code>/login</code> and sign in again when convenient.",
                )
            else:
                status["session"] = "ok"
                status["slots"] = len(slots)
                if not greeted:
                    notify_plain(
                        cfg,
                        f"✅ <b>{esc(cfg.exam_label)}</b> monitor is live and "
                        "logged in — watching Almaty test centres.",
                    )
                    greeted = True
                notify_new_slots(cfg, slots)
            sync_up(cfg)
        except KeyboardInterrupt:
            log.info("stopped by user")
            return 0
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            log.exception("serve iteration failed: %s", exc)

        delay = max(30, interval + random.randint(-jitter, jitter))
        log.info("sleeping %ds", delay)
        wake.wait(delay)
        wake.clear()


def mode_watch(cfg: AppConfig) -> int:
    """Local polling loop: idles (without a browser) until a session exists."""
    interval = max(60, cfg.monitor.interval_seconds)
    jitter = max(0, cfg.monitor.jitter_seconds)
    log.info("watching %s, every ~%ds. Ctrl-C to stop.", cfg.exam_code, interval)
    while True:
        try:
            sync_down(cfg)
            if login_required(cfg):
                log.warning("no session - run `python run.py bootstrap`, idling 60s")
                time.sleep(60)
                continue

            slots, alive = run_check(cfg)
            if not alive:
                notify_plain(
                    cfg,
                    "⚠️ <b>Pearson VUE session expired.</b>\n"
                    "Run <code>python run.py bootstrap</code> to log in again.",
                )
            else:
                notify_new_slots(cfg, slots)
            sync_up(cfg)
        except KeyboardInterrupt:
            log.info("stopped by user")
            return 0
        except Exception as exc:  # noqa: BLE001
            log.exception("check failed: %s", exc)

        time.sleep(max(30, interval + random.randint(-jitter, jitter)))


def mode_bootstrap(cfg: AppConfig) -> int:
    cfg.ensure_dirs()
    with browser_context(**browser_kwargs(cfg)) as context:
        page = first_page(context)
        recorder = NetworkRecorder(page)
        log.info("opening start URL: %s", cfg.start_url)
        page.goto(cfg.start_url, wait_until="domcontentloaded", timeout=cfg.monitor.page_timeout_ms)

        print(
            "\n"
            "================================================================\n"
            " BOOTSTRAP\n"
            "----------------------------------------------------------------\n"
            " Log in with your Pearson VUE / AWS account and navigate to the\n"
            " CLF-C02 seat-availability page for Almaty, then press Enter here.\n"
            "================================================================\n"
        )
        input("Press Enter once the seat-availability page is on screen... ")

        resume_url = page.url
        write_json(session_file(cfg), {"resume_url": resume_url, "saved_at": now_iso()})
        needs_login_file(cfg).unlink(missing_ok=True)
        # Always export cookies too, so the session can be moved to Render.
        try:
            context.storage_state(path=str(state_file(cfg)))
        except Exception as exc:  # noqa: BLE001
            log.warning("could not save storage_state: %s", exc)
        dump_artifacts(cfg, page, recorder)

    sync_up(cfg)
    log.info("saved resume URL: %s", resume_url)
    print(f"\nSaved. Resume URL:\n  {resume_url}\n")
    return 0


def mode_dump(cfg: AppConfig) -> int:
    slots, alive = run_check(cfg, dump=True)
    print(f"\nsession alive: {alive}")
    if not slots:
        print("No in-window slots parsed. Inspect debug/<timestamp>/:")
        print("  - network/*.json  -> the real availability payload")
        print("  - page.html/.png  -> the rendered DOM")
        return 0
    print(f"\n{len(slots)} slot(s) inside {cfg.date_from}..{cfg.date_to}:")
    for slot in sorted(slots, key=lambda s: (s.date, s.time)):
        print(f"  {slot.center_name:45s} {slot.date} {slot.time}  [{slot.source}]")
    return 0


def mode_once(cfg: AppConfig) -> int:
    sync_down(cfg)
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
    sync_up(cfg)
    return 0


def mode_upload_session(cfg: AppConfig) -> int:
    """Push a locally-created session to the Render Key Value instance.

    Lets you log in on your own machine (fast, no VNC) and hand the session to
    the deployed service, instead of fighting noVNC lag over a datacenter link.
    """
    if not remote_state.enabled():
        print("Set PV_REDIS_URL (the Key Value 'external' URL) in .env first.")
        return 1
    if not session_file(cfg).exists():
        print("No local session yet - run `python run.py bootstrap` first.")
        return 1
    remote_state.push(cfg)
    log.info("uploaded session.json + storage_state.json to Redis")
    print("Uploaded. The Render service picks it up within a minute.")
    return 0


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
        choices=["serve", "watch", "bootstrap", "once", "dump", "test-telegram", "upload-session"],
        help="what to do",
    )
    parser.add_argument("--config", type=Path, default=None, help="path to config.json")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.verbose)
    cfg = AppConfig.load(args.config)

    modes = {
        "serve": mode_serve,
        "watch": mode_watch,
        "bootstrap": mode_bootstrap,
        "once": mode_once,
        "dump": mode_dump,
        "test-telegram": mode_test_telegram,
        "upload-session": mode_upload_session,
    }
    return modes[args.mode](cfg)


if __name__ == "__main__":
    raise SystemExit(main())
