"""Turn whatever Pearson VUE renders into a list of :class:`Slot` objects.

Pearson VUE's Web Scheduler is a JavaScript SPA. Two things are true about it:

* the interesting data usually arrives as JSON over XHR/fetch, and
* the DOM is a thin, frequently-changing wrapper around that JSON.

So we attack both: we record JSON responses and scan them, then fall back to the
rendered DOM text. Everything is heuristic and deliberately loose; run
``python run.py dump`` first and the captured payloads tell you exactly which
strategy fires.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

# --------------------------------------------------------------------------- #
# Date / time parsing
# --------------------------------------------------------------------------- #

_DATE_FORMATS = [
    "%Y-%m-%d",
    "%Y-%m-%dT%H:%M:%S",
    "%A, %B %d, %Y",
    "%A, %b %d, %Y",
    "%B %d, %Y",
    "%b %d, %Y",
    "%d %B %Y",
    "%d %b %Y",
    "%m/%d/%Y",
    "%d/%m/%Y",
    "%d.%m.%Y",
]

_DATE_TOKEN_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}"
    r"|[A-Za-z]+ \d{1,2}, \d{4}"
    r"|\d{1,2} [A-Za-z]+ \d{4}"
    r"|\d{1,2}[/.]\d{1,2}[/.]\d{4}"
)

_TIME_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\s*([AaPp][Mm])?\b")


def parse_date_token(value: str) -> date | None:
    """Extract the first date from a string, or ``None``."""
    if not value:
        return None
    text = value.strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    match = _DATE_TOKEN_RE.search(text)
    if not match:
        return None
    token = match.group(0).replace(",", "").strip()
    for fmt in ("%Y-%m-%d", "%B %d %Y", "%b %d %Y", "%d %B %Y", "%d %b %Y",
                "%m/%d/%Y", "%d/%m/%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(token, fmt).date()
        except ValueError:
            continue
    return None


def parse_time_token(value: str) -> str | None:
    """Return the first time in a string as 24h ``HH:MM``, or ``None``."""
    match = _TIME_RE.search(value or "")
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    meridiem = (match.group(3) or "").lower()
    if meridiem == "pm" and hour != 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0
    return f"{hour:02d}:{minute:02d}"


def parse_times(value: str) -> list[str]:
    """Return every unique time in a string as 24h ``HH:MM``, sorted."""
    results: set[str] = set()
    for match in _TIME_RE.finditer(value or ""):
        hour, minute = int(match.group(1)), int(match.group(2))
        meridiem = (match.group(3) or "").lower()
        if meridiem == "pm" and hour != 12:
            hour += 12
        elif meridiem == "am" and hour == 12:
            hour = 0
        results.add(f"{hour:02d}:{minute:02d}")
    return sorted(results)


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #


@dataclass
class Slot:
    center_id: str
    center_name: str
    address: str
    date: str          # ISO YYYY-MM-DD
    time: str          # 24h HH:MM
    source: str = ""
    context: str = ""

    @property
    def key(self) -> str:
        return f"{self.center_id}|{self.date}|{self.time}"

    def is_complete(self) -> bool:
        return bool(self.center_id and self.date and self.time)


@dataclass
class JsonRecord:
    url: str
    status: int
    body: Any


class NetworkRecorder:
    """Collects JSON response bodies from a page as it loads."""

    def __init__(self, page, max_records: int = 400):
        self.records: list[JsonRecord] = []
        self.max_records = max_records
        page.on("response", self._on_response)

    def _on_response(self, response) -> None:
        if len(self.records) >= self.max_records:
            return
        try:
            content_type = (response.headers or {}).get("content-type", "").lower()
            if "json" not in content_type:
                return
            body = response.json()
        except Exception:  # noqa: BLE001 - bodies vanish, CORS, redirects, ...
            return
        self.records.append(JsonRecord(url=response.url, status=response.status, body=body))


# --------------------------------------------------------------------------- #
# Extraction strategies
# --------------------------------------------------------------------------- #


def match_center(text: str, centers: Iterable) -> Any:
    for center in centers:
        if center.matches(text):
            return center
    return None


def _slot_for(center: Any, day: date, time: str, source: str, context: str) -> Slot:
    if center is None:
        return Slot("", "Unknown test centre", "", day.isoformat(), time, source, context[:400])
    return Slot(center.id, center.name, center.full_address, day.isoformat(), time, source, context[:400])


_JSON_KEY_HINTS = (
    "date", "time", "start", "end", "appointment", "slot", "availability",
    "seat", "schedule", "session", "testcenter", "test_center", "delivery",
    "localstart", "utcstart",
)


def _scan_json_node(node: Any, context: str, out: list[tuple[str, str, str]]) -> None:
    if isinstance(node, dict):
        scalars = {k: v for k, v in node.items() if isinstance(v, (str, int, float))}
        text_bits = [str(v) for v in scalars.values()]
        if text_bits:
            local_context = f"{context} | {' '.join(text_bits[:10])}"
        else:
            local_context = context
        local_context = local_context[:2000]

        days: set[str] = set()
        times: set[str] = set()
        for key, value in scalars.items():
            as_text = str(value)
            day = parse_date_token(as_text)
            if day:
                days.add(day.isoformat())
            for parsed_time in parse_times(as_text):
                times.add(parsed_time)
            # A bare time string under a hinting key still counts.
            if parse_time_token(as_text) and any(h in key.lower() for h in _JSON_KEY_HINTS):
                times.add(parse_time_token(as_text))

        if days and times:
            has_hint = any(any(h in k.lower() for h in _JSON_KEY_HINTS) for k in node)
            if has_hint or len(node) <= 10:
                for day in sorted(days):
                    for parsed_time in sorted(times):
                        out.append((day, parsed_time, local_context))

        # Propagate the accumulated context so parent-level strings (e.g. the
        # test-centre name) stay attached to nested appointment objects.
        for key, value in node.items():
            if isinstance(value, (dict, list)):
                _scan_json_node(value, f"{local_context} {key}", out)
    elif isinstance(node, list):
        for item in node:
            _scan_json_node(item, context, out)


def slots_from_network(records: Iterable[JsonRecord], centers: Iterable) -> list[Slot]:
    slots: list[Slot] = []
    for record in records:
        found: list[tuple[str, str, str]] = []
        _scan_json_node(record.body, record.url, found)
        for day, parsed_time, context in found:
            center = match_center(context, centers)
            slots.append(
                Slot(
                    center.id if center else "",
                    center.name if center else "Unknown test centre",
                    center.full_address if center else "",
                    day,
                    parsed_time,
                    source="network",
                    context=context,
                )
            )
    return slots


def slots_from_text(text: str, centers: Iterable) -> list[Slot]:
    """Pair dates with the times listed under them, as rendered in the DOM."""
    centers = list(centers)
    slots: list[Slot] = []
    current_day: date | None = None
    current_center: Any = None

    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        day = parse_date_token(line)
        if day:
            current_day = day
        center = match_center(line, centers)
        if center:
            current_center = center
        if current_day:
            for parsed_time in parse_times(line):
                slots.append(_slot_for(current_center, current_day, parsed_time, "text", line))
    return slots


def slots_from_selectors(page, centers: Iterable, selectors) -> list[Slot]:
    """Optional, selector-driven fallback for when the DOM is the only source."""
    slots: list[Slot] = []
    if selectors.appointment_row:
        try:
            rows = page.query_selector_all(selectors.appointment_row)
        except Exception:  # noqa: BLE001
            rows = []
        for row in rows:
            try:
                text = row.inner_text()
            except Exception:  # noqa: BLE001
                continue
            slots.extend(slots_from_text(text, centers))
    return slots


def _dedupe(slots: Iterable[Slot]) -> list[Slot]:
    unique: dict[str, Slot] = {}
    for slot in slots:
        if not slot.date or not slot.time:
            continue
        # Prefer a slot that resolved to a real test centre.
        existing = unique.get(slot.key)
        if existing is None or (not existing.center_id and slot.center_id):
            unique[slot.key] = slot
    return list(unique.values())


def collect_slots(page, recorder: NetworkRecorder, cfg) -> list[Slot]:
    """Run every strategy and return the merged, de-duplicated result."""
    collected: list[Slot] = []
    collected.extend(slots_from_network(recorder.records, cfg.centers))
    try:
        body_text = page.inner_text("body")
    except Exception:  # noqa: BLE001
        body_text = ""
    collected.extend(slots_from_text(body_text, cfg.centers))
    collected.extend(slots_from_selectors(page, cfg.centers, cfg.selectors))
    return _dedupe(collected)


def within_window(slot: Slot, cfg) -> bool:
    try:
        day = date.fromisoformat(slot.date)
    except (ValueError, TypeError):
        return False
    try:
        start = date.fromisoformat(cfg.date_from)
        end = date.fromisoformat(cfg.date_to)
    except (ValueError, TypeError):
        return True
    return start <= day <= end


def save_network_dump(records: Iterable[JsonRecord], directory: Path) -> int:
    import json

    directory.mkdir(parents=True, exist_ok=True)
    count = 0
    for index, record in enumerate(records):
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", record.url)[-120:]
        path = directory / f"{index:03d}_{safe}.json"
        payload = {"url": record.url, "status": record.status, "body": record.body}
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        count += 1
    return count
