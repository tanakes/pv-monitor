"""Configuration loading for the Pearson VUE monitor.

Non-secret settings live in ``config.json``. Secrets (the Telegram bot token and
chat id) live in ``.env`` so they are never committed.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

# Project root = the folder that contains this package.
ROOT = Path(__file__).resolve().parent.parent


def _env_dir(key: str, fallback: Path) -> Path:
    """Directory override via env var (used to point at a mounted disk)."""
    value = os.environ.get(key, "").strip()
    return Path(value) if value else fallback


def _env_bool(key: str, fallback: bool) -> bool:
    value = os.environ.get(key, "").strip().lower()
    if not value:
        return fallback
    return value not in ("0", "false", "no", "off")


def load_dotenv(path: Path) -> None:
    """Minimal ``KEY=VALUE`` .env loader with no external dependency.

    Real environment variables always win over the file, so you can override on
    the fly (e.g. in a container or CI) without editing the file.
    """
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


@dataclass
class TestCenter:
    """One Pearson VUE test centre we care about."""

    id: str
    name: str
    address: str
    city: str = ""
    postal_code: str = ""
    country: str = ""
    distance_mi: float | None = None

    @property
    def full_address(self) -> str:
        parts = [self.address, self.city, self.postal_code, self.country]
        return ", ".join(part for part in parts if part)

    def matches(self, text: str) -> bool:
        """Loose match of this centre against free text from a page or payload."""
        if not text:
            return False
        haystack = text.lower()
        if self.name.lower() in haystack:
            return True
        # Fall back to the first distinctive address token / the postal code.
        for token in (self.address.lower().split(",")[0], self.postal_code):
            token = token.strip()
            if len(token) >= 4 and token in haystack:
                return True
        return False


@dataclass
class MonitorSettings:
    interval_seconds: int = 900
    jitter_seconds: int = 120
    headless: bool = False
    page_timeout_ms: int = 60000

    def __post_init__(self) -> None:
        self.interval_seconds = int(self.interval_seconds)
        self.jitter_seconds = int(self.jitter_seconds)
        self.headless = bool(self.headless)
        self.page_timeout_ms = int(self.page_timeout_ms)


@dataclass
class Selectors:
    """CSS selectors for the DOM fallback parser (all optional)."""

    ready_probe: str = ""
    available_day: str = ""
    appointment_row: str = ""
    show_all_button: str = ""
    next_month_button: str = ""


@dataclass
class ReplayStep:
    """A single low-level UI action used to re-drive the scheduling flow."""

    action: str  # goto | click | fill | press | wait_for | sleep
    target: str = ""
    value: str = ""
    timeout_ms: int = 30000


@dataclass
class AppConfig:
    exam_code: str
    program: str
    exam_label: str
    date_from: str
    date_to: str
    centers: list[TestCenter]
    monitor: MonitorSettings
    selectors: Selectors
    start_url: str
    replay_steps: list[ReplayStep] = field(default_factory=list)
    telegram_token: str = ""
    telegram_chat_id: str = ""
    profile_dir: Path = ROOT / "profile"
    state_dir: Path = ROOT / "state"
    debug_dir: Path = ROOT / "debug"

    @classmethod
    def load(cls, path: Path | None = None) -> "AppConfig":
        path = path or (ROOT / "config.json")
        load_dotenv(ROOT / ".env")
        raw = json.loads(path.read_text(encoding="utf-8"))

        centers = [
            TestCenter(
                id=item["id"],
                name=item["name"],
                address=item.get("address", ""),
                city=item.get("city", ""),
                postal_code=item.get("postal_code", ""),
                country=item.get("country", ""),
                distance_mi=item.get("distance_mi"),
            )
            for item in raw.get("test_centers", [])
        ]

        monitor = MonitorSettings(**raw.get("monitor", {}))
        monitor.headless = _env_bool("PV_HEADLESS", monitor.headless)
        if os.environ.get("PV_INTERVAL_SECONDS", "").strip():
            monitor.interval_seconds = int(os.environ["PV_INTERVAL_SECONDS"])
        selectors = Selectors(**raw.get("selectors", {}))
        steps = [ReplayStep(**step) for step in raw.get("replay_steps", [])]

        return cls(
            exam_code=raw["exam"]["code"],
            program=raw["exam"].get("program", ""),
            exam_label=raw["exam"].get("label", raw["exam"]["code"]),
            date_from=raw["date_window"]["from"],
            date_to=raw["date_window"]["to"],
            centers=centers,
            monitor=monitor,
            selectors=selectors,
            start_url=raw["start_url"],
            replay_steps=steps,
            telegram_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
            profile_dir=_env_dir("PV_PROFILE_DIR", ROOT / raw.get("profile_dir", "profile")),
            state_dir=_env_dir("PV_STATE_DIR", ROOT / raw.get("state_dir", "state")),
            debug_dir=_env_dir("PV_DEBUG_DIR", ROOT / raw.get("debug_dir", "debug")),
        )

    def ensure_dirs(self) -> None:
        for directory in (self.profile_dir, self.state_dir, self.debug_dir):
            directory.mkdir(parents=True, exist_ok=True)

    def center_by_id(self, center_id: str) -> TestCenter | None:
        for center in self.centers:
            if center.id == center_id:
                return center
        return None
