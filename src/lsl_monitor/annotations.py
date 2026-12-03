"""Reading JSON annotation markers: one-line labels and session progress.

Markers that follow the lsl-json-annotation-guide carry one JSON object per
sample: an `event_name`, a `phase` (`start`, `end`, or `update`), an `event_id`,
the `hierarchy` of containers the event sits in (session, block, condition,
trial, ...), and free `data`. Any marker that is not such an object is ignored
here, so plain-text marker streams are unaffected.
"""

from __future__ import annotations

import json
import re
import string
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from lsl_monitor.config import DEFAULT_TRIAL_EVENT, DEFAULT_TRIAL_FIELD
from lsl_monitor.model import MarkerEvent

#: `data` field read for the number of trials in the current block or condition.
TRIALS_IN_BLOCK_FIELD = "n_trials"

#: Block id that marks practice trials, which have no session-wide number.
PRACTICE_BLOCK_ID = "practice"

#: Label drawn for a filtered marker when the view does not set `marker_label`.
DEFAULT_MARKER_LABEL = "{event_name} {event_id}"

_DIGITS = re.compile(r"(\d+)(?!.*\d)")
_FORMATTER = string.Formatter()


@lru_cache(maxsize=8192)
def parse_annotation(text: str) -> dict[str, Any] | None:
    """Return a marker's JSON annotation object, or `None` for any other text.

    Results are cached by text: every annotation carries a unique `event_uid`,
    so the cache maps each marker to its own parse and repeated panel refreshes
    stay cheap. The returned dict is shared and must not be modified.
    """

    stripped = text.lstrip()
    if not stripped.startswith("{"):
        return None
    try:
        value = json.loads(stripped)
    except ValueError:
        return None
    if not isinstance(value, dict) or not isinstance(value.get("event_name"), str):
        return None
    return value


def _data(annotation: dict[str, Any]) -> dict[str, Any]:
    data = annotation.get("data")
    return data if isinstance(data, dict) else {}


def hierarchy_ids(annotation: dict[str, Any]) -> dict[str, str]:
    """Map each enclosing container level, e.g. `block`, to its id."""

    levels: dict[str, str] = {}
    hierarchy = annotation.get("hierarchy")
    if not isinstance(hierarchy, list):
        return levels
    for node in hierarchy:
        if isinstance(node, dict) and isinstance(node.get("level"), str):
            levels[node["level"]] = str(node.get("id", ""))
    return levels


def is_start(annotation: dict[str, Any]) -> bool:
    """Whether an annotation opens its event; instant events carry no phase."""

    return annotation.get("phase", "start") == "start"


def matches_events(annotation: dict[str, Any], event_names: Iterable[str]) -> bool:
    """Whether an annotation is the start of one of the named events."""

    return annotation["event_name"] in event_names and is_start(annotation)


class _Fields(dict):
    """Template values; a field the marker lacks renders empty."""

    def __missing__(self, key: str) -> str:
        return ""


def label_fields(annotation: dict[str, Any]) -> dict[str, str]:
    """Flatten an annotation into the names a `marker_label` template can use.

    The names are the marker's own `event_name`, `event_id`, and `phase`, every
    hierarchy level id by level name (`block`, `condition`, ...), and every
    `data` field. Hierarchy levels win over equally named `data` fields, and the
    marker's own fields win over both.
    """

    fields: dict[str, str] = {}
    for key, value in _data(annotation).items():
        if isinstance(value, (str, int, float, bool)):
            fields[key] = str(value)
    fields.update(hierarchy_ids(annotation))
    for key in ("event_name", "event_id", "phase"):
        if key in annotation:
            fields[key] = str(annotation[key])
    return fields


def format_label(template: str, annotation: dict[str, Any]) -> str:
    """Fill a label template from an annotation, dropping empty parts.

    Literal text between two fields is dropped together with an empty field, so
    `"{trial_global} · {prompted_word}"` reads just the word for a practice
    trial that has no session-wide number.
    """

    fields = _Fields(label_fields(annotation))
    text = ""
    first_field = True
    seen_value = False
    last_filled = False
    separator = ""
    for literal, name, spec, conversion in _FORMATTER.parse(template):
        if name is None:
            # Text after the last field belongs to it, so it goes when it does.
            if first_field or last_filled:
                text += literal
            continue
        value = format(_FORMATTER.convert_field(fields[name], conversion), spec or "")
        if first_field:
            text += literal
            first_field = False
        elif value and seen_value:
            text += literal if last_filled else separator
        elif last_filled:
            separator = literal
        if value:
            text += value
            seen_value = True
        last_filled = bool(value)
    return text.strip() or annotation["event_name"]


def trailing_number(value: Any) -> int | None:
    """Return the last run of digits in a value, e.g. `27` for `trial-027`."""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    match = _DIGITS.search(str(value))
    return int(match.group(1)) if match else None


@dataclass(frozen=True)
class SessionProgress:
    """Where a running session is, read from its newest annotation markers."""

    #: `waiting` (no trial yet), `running`, `rest`, `ended`, or `aborted`.
    status: str = "waiting"
    #: Session-wide number of the current trial; `None` in practice.
    trial_number: int | None = None
    trial_in_block: int | None = None
    trials_in_block: int | None = None
    block_id: str | None = None
    block_number: int | None = None
    condition_id: str | None = None
    practice: bool = False


def session_progress(
    markers: Iterable[MarkerEvent],
    positions: Iterable[int] | None = None,
    trial_event: str = DEFAULT_TRIAL_EVENT,
    trial_field: str = DEFAULT_TRIAL_FIELD,
) -> SessionProgress:
    """Read the session's progress from markers, oldest first.

    The scan walks back from the newest marker and stops at the start of the
    current trial (or of the current session), so its cost does not grow with
    session length. It reads the marker history rather than a time window,
    because a rest can last far longer than any marker roll.
    """

    selected = set(positions) if positions is not None else None
    status: str | None = None
    trial: dict[str, Any] | None = None
    trials_in_block: int | None = None
    for event in reversed(tuple(markers)):
        if selected is not None and event.position not in selected:
            continue
        annotation = parse_annotation(event.text)
        if annotation is None:
            continue
        name = annotation["event_name"]
        phase = annotation.get("phase", "start")
        if name == "recording_session":
            if phase == "start":
                break
            if phase == "end" and status is None:
                cancelled = annotation.get("terminal_status") == "cancelled"
                status = "aborted" if cancelled else "ended"
            continue
        if trial is None:
            if name == "rest_period" and status is None and phase in ("start", "end"):
                status = "rest" if phase == "start" else "running"
            elif name == trial_event and phase == "start":
                trial = annotation
                status = status or "running"
            continue
        count = trailing_number(_data(annotation).get(TRIALS_IN_BLOCK_FIELD))
        if count is not None and phase == "start":
            trials_in_block = count
            break
    if trial is None:
        return SessionProgress(status=status if status in ("ended", "aborted") else "waiting")
    levels = hierarchy_ids(trial)
    block_id = levels.get("block")
    practice = block_id == PRACTICE_BLOCK_ID
    return SessionProgress(
        status=status or "running",
        trial_number=None if practice else trailing_number(_data(trial).get(trial_field)),
        trial_in_block=trailing_number(trial.get("event_id")),
        trials_in_block=trials_in_block,
        block_id=block_id,
        block_number=None if practice or block_id is None else trailing_number(block_id),
        condition_id=levels.get("condition"),
        practice=practice,
    )
