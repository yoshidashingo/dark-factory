"""Optional, content-free local JSONL progress events."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, TextIO


_RUN_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
_TIME_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z\Z")
_STAGES = frozenset(
    {"analyze", "graph", "requirements", "spec", "implement", "preview", "verify", "report"}
)
_STATES = frozenset({"started", "waiting", "passed", "blocked", "failed"})
_MAX_ATTEMPT = 100_000


def make_event(run_id: str, stage: str, attempt: int, state: str) -> dict[str, Any]:
    """Build one fixed-schema progress event with a UTC millisecond timestamp."""

    return validate_event(
        {
            "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "run_id": run_id,
            "stage": stage,
            "attempt": attempt,
            "state": state,
        }
    )


def validate_event(value: Any) -> dict[str, Any]:
    """Whitelist fixed progress metadata, rejecting content-bearing fields."""

    if not isinstance(value, dict) or set(value) != {"time", "run_id", "stage", "attempt", "state"}:
        raise ValueError("Invalid progress event")
    event_time = value.get("time")
    run_id = value.get("run_id")
    stage = value.get("stage")
    attempt = value.get("attempt")
    state = value.get("state")
    if not isinstance(event_time, str) or not _TIME_RE.fullmatch(event_time):
        raise ValueError("Invalid progress event")
    try:
        datetime.strptime(event_time, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError as exc:
        raise ValueError("Invalid progress event") from exc
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
        raise ValueError("Invalid progress event")
    if not isinstance(stage, str) or stage not in _STAGES:
        raise ValueError("Invalid progress event")
    if type(attempt) is not int or not 1 <= attempt <= _MAX_ATTEMPT:
        raise ValueError("Invalid progress event")
    if not isinstance(state, str) or state not in _STATES:
        raise ValueError("Invalid progress event")
    return {
        "time": event_time,
        "run_id": run_id,
        "stage": stage,
        "attempt": attempt,
        "state": state,
    }


def write_event(stream: TextIO, value: Any) -> bool:
    """Write one JSONL event; reporting failures never change workflow gates."""

    try:
        event = validate_event(value)
        line = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        written = stream.write(line)
        if written is not None and written != len(line):
            return False
        stream.flush()
        return True
    except (OSError, ValueError, TypeError, UnicodeError):
        return False
