"""Playwright browser plumbing.

Pearson VUE sits behind Akamai Bot Manager. A plain HTTP client gets the
"your browser does not meet our security requirements" wall, so every request
must come from a real browser.

Two ways to keep the logged-in session:

* **profile** (``state_path=None``) - a persistent Chromium profile dir. Best for
  local use, where the disk survives between runs.
* **state** (``state_path=<file>``) - a throwaway context seeded from a
  ``storage_state.json`` file, written back on close. Required on Render's free
  tier, where the disk is wiped on every restart and the blob is stored in Redis
  instead (see :mod:`pvmon.remote_state`).
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from playwright.sync_api import BrowserContext, sync_playwright

log = logging.getLogger(__name__)

# Flags that quiet the most obvious "this is automation" signals.
LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--disable-infobars",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-dev-shm-usage",
]

# Required inside containers (Render/Docker); only added when asked so local runs
# stay sandboxed.
SANDBOX_OFF_ARGS = ["--no-sandbox", "--disable-setuid-sandbox"]

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _launch_args() -> list[str]:
    args = list(LAUNCH_ARGS)
    if os.environ.get("PV_NO_SANDBOX", "").strip().lower() not in ("", "0", "false", "no", "off"):
        args += SANDBOX_OFF_ARGS
    return args


def _proxy() -> dict | None:
    proxy_url = os.environ.get("PV_PROXY_URL", "").strip()
    return {"server": proxy_url} if proxy_url else None


def _viewport() -> dict:
    """Viewport size, overridable with PV_VIEWPORT=WxH.

    A smaller viewport over VNC means far less data on the wire, which is the
    single biggest lever on noVNC smoothness.
    """
    raw = os.environ.get("PV_VIEWPORT", "").strip().lower()
    if "x" in raw:
        try:
            width, height = raw.split("x", 1)
            return {"width": int(width), "height": int(height)}
        except ValueError:
            pass
    return {"width": 1366, "height": 900}


def _context_kwargs() -> dict:
    return {
        "viewport": _viewport(),
        "user_agent": USER_AGENT,
        "locale": "en-US",
        "timezone_id": "Asia/Almaty",
    }


def _launch_browser(playwright, headless: bool):
    """Launch a plain Chromium/Chrome, preferring a real Chrome install."""
    options = {"headless": headless, "args": _launch_args()}
    proxy = _proxy()
    if proxy:
        options["proxy"] = proxy
    try:
        return playwright.chromium.launch(channel="chrome", **options)
    except Exception:  # noqa: BLE001 - no Chrome installed, use bundled Chromium
        return playwright.chromium.launch(**options)


def _launch_stateful(playwright, state_path: Path, headless: bool) -> BrowserContext:
    browser = _launch_browser(playwright, headless)
    kwargs = _context_kwargs()
    if state_path.exists():
        kwargs["storage_state"] = str(state_path)
    return browser.new_context(**kwargs)


def _launch_persistent(playwright, profile_dir: Path, headless: bool) -> BrowserContext:
    options = dict(
        user_data_dir=str(profile_dir),
        headless=headless,
        args=_launch_args(),
        **_context_kwargs(),
    )
    proxy = _proxy()
    if proxy:
        options["proxy"] = proxy
    try:
        return playwright.chromium.launch_persistent_context(channel="chrome", **options)
    except Exception:  # noqa: BLE001
        return playwright.chromium.launch_persistent_context(**options)


def _save_state(context: BrowserContext, state_path: Path) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        context.storage_state(path=str(state_path))
    except Exception as exc:  # noqa: BLE001
        log.warning("could not save storage_state: %s", exc)


@contextmanager
def browser_context(
    profile_dir: Path,
    headless: bool,
    state_path: Path | None = None,
) -> Iterator[BrowserContext]:
    """Yield a browser context and always clean up.

    ``state_path`` selects the session-persistence strategy described above.
    """
    profile_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        if state_path is not None:
            context = _launch_stateful(playwright, Path(state_path), headless)
            try:
                yield context
            finally:
                _save_state(context, Path(state_path))
                context.close()
        else:
            context = _launch_persistent(playwright, profile_dir, headless)
            try:
                yield context
            finally:
                context.close()


def first_page(context: BrowserContext):
    """Return the context's first tab, opening one if it has none."""
    return context.pages[0] if context.pages else context.new_page()
