"""Keep the logged-in session across restarts, without a persistent disk.

Render's free tier has no disk, so the Chromium profile is wiped on every
restart. Only the small ``storage_state.json`` blob (cookies + localStorage) is
worth keeping. Two free stores are supported:

* **Postgres** (``PV_DATABASE_URL``) - disk-backed, survives restarts.
  This is the preferred backend; the free Key Value plan is memory-only.
* **Render Key Value / Redis** (``PV_REDIS_URL``) - in-memory on the free plan,
  so the session can be lost when the instance restarts.

With neither variable set every function is a no-op and the monitor falls back to
a normal on-disk profile (local runs).
"""

from __future__ import annotations

import logging
import os

log = logging.getLogger(__name__)

_SESSION_KEY = "pv:session"
_STORE_KEY = "pv:storage_state"
_TABLE = "pv_state"

_CREATE_SQL = (
    f"CREATE TABLE IF NOT EXISTS {_TABLE} ("
    "  key text PRIMARY KEY,"
    "  value bytea NOT NULL,"
    "  updated_at timestamptz NOT NULL DEFAULT now()"
    ")"
)


def database_url() -> str:
    return os.environ.get("PV_DATABASE_URL", "").strip()


def redis_url() -> str:
    return os.environ.get("PV_REDIS_URL", "").strip()


def backend() -> str:
    """Which store is active: ``postgres``, ``redis`` or ``none``."""
    if database_url():
        return "postgres"
    if redis_url():
        return "redis"
    return "none"


def enabled() -> bool:
    return backend() != "none"


# --------------------------------------------------------------------------- #
# Backends
# --------------------------------------------------------------------------- #


def _pg_load(keys: list[str]) -> dict[str, bytes]:
    import psycopg

    with psycopg.connect(database_url(), connect_timeout=10) as conn:
        with conn.cursor() as cur:
            cur.execute(_CREATE_SQL)
            cur.execute(f"SELECT key, value FROM {_TABLE} WHERE key = ANY(%s)", (keys,))
            return {row[0]: bytes(row[1]) for row in cur.fetchall()}


def _pg_store(items: dict[str, bytes]) -> None:
    import psycopg

    with psycopg.connect(database_url(), connect_timeout=10) as conn:
        with conn.cursor() as cur:
            cur.execute(_CREATE_SQL)
            for key, value in items.items():
                cur.execute(
                    f"INSERT INTO {_TABLE} (key, value) VALUES (%s, %s) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
                    (key, value),
                )
        conn.commit()


def _redis_client():
    import redis

    return redis.from_url(redis_url(), socket_timeout=15, socket_connect_timeout=15)


def _redis_load(keys: list[str]) -> dict[str, bytes]:
    client = _redis_client()
    found: dict[str, bytes] = {}
    for key in keys:
        value = client.get(key)
        if value is not None:
            found[key] = value if isinstance(value, bytes) else str(value).encode("utf-8")
    return found


def _redis_store(items: dict[str, bytes]) -> None:
    client = _redis_client()
    for key, value in items.items():
        client.set(key, value)


_LOADERS = {"postgres": _pg_load, "redis": _redis_load}
_STORERS = {"postgres": _pg_store, "redis": _redis_store}


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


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
        stored = _LOADERS[backend()]([_SESSION_KEY, _STORE_KEY])
        if _SESSION_KEY in stored:
            session_path.write_bytes(stored[_SESSION_KEY])
        if _STORE_KEY in stored:
            (cfg.state_dir / "storage_state.json").write_bytes(stored[_STORE_KEY])
        log.debug("state pull via %s: %s", backend(), sorted(stored))
    except Exception as exc:  # noqa: BLE001 - never let storage kill a check
        log.warning("state pull failed: %s", exc)
    return session_path.exists()


def push(cfg) -> None:
    """Upload the current session + cookies back to the store."""
    if not enabled():
        return

    items: dict[str, bytes] = {}
    session_path = cfg.state_dir / "session.json"
    store_path = cfg.state_dir / "storage_state.json"
    if session_path.exists():
        items[_SESSION_KEY] = session_path.read_bytes()
    if store_path.exists():
        items[_STORE_KEY] = store_path.read_bytes()
    if not items:
        return

    try:
        _STORERS[backend()](items)
        log.debug("state push via %s ok", backend())
    except Exception as exc:  # noqa: BLE001
        log.warning("state push failed: %s", exc)
