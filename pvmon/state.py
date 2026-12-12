"""Tiny JSON persistence helpers and the "already notified" store."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


class SeenStore:
    """Remembers slot keys already sent, so Telegram is not spammed."""

    def __init__(self, path: Path):
        self.path = path
        self.seen: set[str] = set(read_json(path, []))

    def filter_new(self, keys: Iterable[str]) -> list[str]:
        return [key for key in keys if key not in self.seen]

    def add(self, keys: Iterable[str]) -> None:
        self.seen.update(keys)
        write_json(self.path, sorted(self.seen))

    def forget(self, keys: Iterable[str]) -> None:
        self.seen.difference_update(keys)
        write_json(self.path, sorted(self.seen))
