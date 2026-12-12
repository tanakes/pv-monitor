"""Keep the logged-in session across restarts using a Render Key Value (Redis).

Render's free tier has no persistent disk, so the Chromium profile is wiped every
time the instance restarts. Only the small ``storage_state.json`` blob (cookies +
localStorage) is worth keeping, and a free Key Value instance is the cheapest
place to put it.

If ``PV_REDIS_URL`` is not set, every function here degrades to a no-op and the
monitor uses a normal on-disk profile (local runs).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)

_SESSION_KEY = "pv:session"
_STORE_KEY = "pv:storage_state"


def redis_url() -> str:
    return os.environ.get("PV_REDIS_URL", "").strip()


def enabled() -> bool:
    return bool(redis_url())


def _client():
    # Imported lazily so a local run without Redis still works.
    import redis

    return redis.from_url(redis_url(), socket_timeout=15, socket_connect_timeout=15)


def _as_bytes(value) -> bytes:
    return value if isinstance(value, bytes) else str(value).encode("utf-8")


def pull(cfg) -> bool:
    """Copy the stored session into the local state dir.

    Returns ``True`` if a session file is present afterwards, so the caller can
    clear the ``NEEDS_LOGIN`` flag.
    """
    session_path = cfg.state_dir / "session.json"
    if not enabled():
        return session_path.exists()

    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    try:
        client = _client()
        session = client.get(_SESSION_KEY)
        store = client.get(_STORE_KEY)
        if session:
            session_path.write_bytes(_as_bytes(session))
        if store:
            (cfg.state_dir / "storage_state.json").write_bytes(_as_bytes(store))
        log.debug("state pull: session=%s store=%s", bool(session), bool(store))
    except Exception as exc:  # noqa: BLE001 - never let storage kill a check
        log.warning("state pull failed: %s", exc)
    return session_path.exists()


def push(cfg) -> None:
    """Upload the current session + cookies back to Redis."""
    if not enabled():
        return
    try:
        client = _client()
        session_path = cfg.state_dir / "session.json"
        store_path = cfg.state_dir / "storage_state.json"
        if session_path.exists():
            client.set(_SESSION_KEY, session_path.read_bytes())
        if store_path.exists():
            client.set(_STORE_KEY, store_path.read_bytes())
        log.debug("state push ok")
    except Exception as exc:  # noqa: BLE001
        log.warning("state push failed: %s", exc)


def forget() -> None:
    """Drop the stored session (used when it is known to be dead)."""
    if not enabled():
        return
    try:
        _client().delete(_SESSION_KEY, _STORE_KEY)
    except Exception as exc:  # noqa: BLE001
        log.warning("state forget failed: %s", exc)
