"""Playwright browser plumbing.

Pearson VUE sits behind Akamai Bot Manager. A plain HTTP client gets the
"your browser does not meet our security requirements" wall, so every request
must come from a real browser. We therefore use a *persistent* Chromium profile:
you log in once in headed mode, and the profile keeps the Akamai/session cookies
alive between runs. Replacing this with copied cookies does not work because the
anti-bot checks bind those cookies to a live browser fingerprint.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from playwright.sync_api import BrowserContext, sync_playwright

# Flags that quiet the most obvious "this is automation" signals.
LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--disable-infobars",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-dev-shm-usage",
]

# Sandbox flags are required inside containers (Render/Docker) and harmful
# nowhere, but we only add them when explicitly asked so local runs stay sandboxed.
SANDBOX_OFF_ARGS = ["--no-sandbox", "--disable-setuid-sandbox"]


def _launch_args() -> list[str]:
    args = list(LAUNCH_ARGS)
    if os.environ.get("PV_NO_SANDBOX", "").strip().lower() not in ("", "0", "false", "no", "off"):
        args += SANDBOX_OFF_ARGS
    return args


def _proxy() -> dict | None:
    """Optional outbound proxy (e.g. a residential proxy to dodge IP blocks)."""
    proxy_url = os.environ.get("PV_PROXY_URL", "").strip()
    return {"server": proxy_url} if proxy_url else None


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _launch_context(playwright, profile_dir: Path, headless: bool) -> BrowserContext:
    """Launch a persistent context, preferring a real Chrome install.

    Real Chrome is less likely to trip Akamai than the bundled Chromium build. If
    Chrome is not installed we silently fall back to Chromium.
    """
    options = dict(
        user_data_dir=str(profile_dir),
        headless=headless,
        args=_launch_args(),
        viewport={"width": 1366, "height": 900},
        user_agent=USER_AGENT,
        locale="en-US",
        timezone_id="Asia/Almaty",
    )
    proxy = _proxy()
    if proxy:
        options["proxy"] = proxy
    try:
        return playwright.chromium.launch_persistent_context(channel="chrome", **options)
    except Exception:  # noqa: BLE001 - any failure here just means "no Chrome"
        return playwright.chromium.launch_persistent_context(**options)


@contextmanager
def browser_context(profile_dir: Path, headless: bool) -> Iterator[BrowserContext]:
    """Yield a persistent browser context and always close it afterwards."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        context = _launch_context(playwright, profile_dir, headless)
        try:
            yield context
        finally:
            context.close()


def first_page(context: BrowserContext):
    """Return the profile's first tab, opening one if the profile has none."""
    return context.pages[0] if context.pages else context.new_page()
