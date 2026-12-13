"""Fail-closed eligibility for bounded retries of persisted transient failures."""

from __future__ import annotations

from typing import Any


_RETRYABLE_FAILURE_CLASSES = frozenset({"model_timeout"})


def should_retry_transient(
    state: Any,
    stage: str,
    *,
    max_stage_attempts: int,
    expected_attempt: Any,
) -> bool:
    """Retry only a newly recorded model timeout with budget left.

    This predicate reads the durable attempt count and latest history entry.
    BLOCK verdicts, deterministic refusals, malformed records, and exhausted
    stages always return false. Resume cannot reset the count because it is
    taken from persisted state.
    """

    if (
        not isinstance(state, dict)
        or not isinstance(stage, str)
        or type(max_stage_attempts) is not int
        or max_stage_attempts < 1
        or type(expected_attempt) is not int
        or expected_attempt < 1
    ):
        return False
    stages = state.get("stages")
    record = stages.get(stage) if isinstance(stages, dict) else None
    if not isinstance(record, dict) or record.get("status") != "failed":
        return False
    attempts = record.get("attempts")
    history = record.get("history")
    if (
        type(attempts) is not int
        or attempts < 1
        or attempts >= max_stage_attempts
        or attempts != expected_attempt
        or not isinstance(history, list)
        or len(history) != attempts
    ):
        return False
    latest = history[-1] if history else None
    failure_class = latest.get("failure_class") if isinstance(latest, dict) else None
    return bool(
        isinstance(latest, dict)
        and type(latest.get("attempt")) is int
        and latest.get("attempt") == expected_attempt
        and latest.get("status") == "failed"
        and isinstance(failure_class, str)
        and failure_class in _RETRYABLE_FAILURE_CLASSES
    )
