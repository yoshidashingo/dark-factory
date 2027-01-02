"""Fail-closed eligibility for bounded retries of persisted transient failures."""

from __future__ import annotations

from typing import Any


_RETRYABLE_FAILURE_CLASSES = frozenset({"model_timeout"})

# How many feedback and failed check IDs an attempt saves. A full list may be cut off.
SAVED_ID_LIMIT = 10

# 0.15.0 reads any message here, so an old version can still open the run.
INTERRUPTED_AFTER_BLOCK = "Stage execution was interrupted after a review said BLOCK"
FAILED_AFTER_BLOCK = "The attempt failed after a review said BLOCK"
REVIEW_UNREAD = "The answer of a review could not be read in full, so its verdict is unknown"


def ended_after_block(entry: Any) -> bool:
    """Whether a review said BLOCK in an attempt that ended without its reason and IDs."""
    return (
        isinstance(entry, dict)
        and entry.get("status") in {"failed", "interrupted"}
        and isinstance(entry.get("cause"), dict)
        and str(entry["cause"].get("message")).removesuffix(f". {REVIEW_UNREAD}").endswith(
            (INTERRUPTED_AFTER_BLOCK, FAILED_AFTER_BLOCK))
    )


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


def pending_test_failure(history: Any) -> dict[str, Any] | None:
    """The repository test failure that the next implement attempt has to repair.

    Model timeouts since then change nothing, so the failure still stands.
    """
    if not isinstance(history, list):
        return None
    for entry in reversed(history):
        if not isinstance(entry, dict) or entry.get("status") != "failed":
            return None
        if entry.get("failure_class") == "repository_test_failed":
            return entry
        if entry.get("failure_class") != "model_timeout":
            return None
    return None


def _strings(entry: Any, key: str) -> set[str]:
    value = entry.get(key) if isinstance(entry, dict) else None
    return {item for item in value if isinstance(item, str)} if isinstance(value, list) else set()


def resolved_findings(
    prev_entry: Any, last_entry: Any, last_review: Any, prev_failed: set[str] | None = None,
) -> int:
    """Count what the last attempt resolved: findings the reviewer cleared and checks that now pass.

    A check that the last attempt did not run is not resolved. ``last_review`` is the last attempt's
    saved review, which lists every check. Without that list, a full list of failed IDs may be cut
    off, so no check counts. ``prev_failed`` is every check that the earlier attempt failed, when
    its saved list was cut off; without it only the saved IDs can count.
    """
    resolution = last_review.get("prior_block_resolution") if isinstance(last_review, dict) else None
    feedback = resolution.get("feedback") if isinstance(resolution, dict) else None
    cleared = sum(
        isinstance(item, dict) and item.get("disposition") == "cleared"
        for item in (feedback if isinstance(feedback, list) else [])
    )
    checks = last_review.get("checks") if isinstance(last_review, dict) else None
    failed = _strings(last_entry, "failed_check_ids")
    if isinstance(checks, list):
        ran = [item for item in checks if isinstance(item, dict) and isinstance(item.get("id"), str)]
        passed = {item["id"] for item in ran if item.get("passed") is True}
        passed -= {item["id"] for item in ran if item.get("passed") is not True}
    elif len(failed) < SAVED_ID_LIMIT:
        passed = _strings(last_entry, "emitted_check_ids") - failed
    else:
        passed = set()
    if prev_failed is None:
        prev_failed = _strings(prev_entry, "failed_check_ids")
    return cleared + len(prev_failed & passed)


def auto_repair_decision(
    record: Any,
    *,
    max_attempts: int,
    last_review: Any,
    deliverable: bool,
    continued_from: int | None,
    previous_failed: set[str] | None = None,
) -> tuple[str, str] | None:
    """Decide whether to make another attempt after a BLOCK.

    None leaves the normal behaviour. The decision only picks the next action;
    it never changes a verdict. A failed repository test is repaired the same
    way, although no review was made. ``record`` is the persisted stage record,
    ``continued_from`` the BLOCK attempt that the latest attempt was an automatic
    repair of. ``previous_failed`` is passed to ``resolved_findings`` for the BLOCK before the latest.
    Malformed input stops.
    """
    malformed = ("stop", "not_repairable")
    if not isinstance(record, dict):
        return malformed
    attempts, history = record.get("attempts"), record.get("history", [])
    if (
        type(attempts) is not int
        or not isinstance(history, list)
        or len(history) != attempts
        or not all(isinstance(item, dict) for item in history)
    ):
        return malformed
    if record.get("status") == "running":
        return None
    if record.get("status") == "failed" and pending_test_failure(history) is not None:
        if attempts >= max_attempts:
            return "stop", "attempts_exhausted"
        return "continue", "test_failed"
    blocked = [item for item in history if item.get("status") == "blocked"]
    if not blocked or record.get("status") == "passed":
        return None
    if attempts >= max_attempts:
        return "stop", "attempts_exhausted"
    latest = history[-1]
    unread = blocked[-1].get("reviewer_verdict") == "BLOCK"
    undeliverable = "stop", "review_unreadable" if unread else "nothing_to_repair"
    if latest.get("status") != "blocked":
        if latest.get("status") == "interrupted":
            return "stop", "interrupted"
        if latest.get("failure_class") == "blocked_artifact_replay":
            return "stop", "same_artifact"
        if ended_after_block(latest):
            return "stop", "review_unreadable"
        if latest.get("failure_class") == "model_timeout" and continued_from == blocked[-1].get("attempt"):
            return ("continue", "timeout") if deliverable else undeliverable
        return malformed
    if not deliverable:
        return undeliverable
    if (
        len(blocked) >= 2
        and latest.get("reason_code") == blocked[-2].get("reason_code")
        and resolved_findings(blocked[-2], latest, last_review, previous_failed) == 0
    ):
        return "stop", "no_progress"
    return "continue", "blocked"
