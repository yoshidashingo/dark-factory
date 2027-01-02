"""Durable, fail-closed run state for the factory pipeline."""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import closing, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator

from . import clarification, codekb_draft, expectations, interventions, retry_policy, self_host as _self_host, sources, storage
from .agents import STOP_REQUESTED, UNREAD_NOT_SETTLED
from .clarification import MAX_CRITERIA, MAX_REQUIREMENTS
from .retry_policy import FAILED_AFTER_BLOCK, INTERRUPTED_AFTER_BLOCK, REVIEW_UNREAD, ended_after_block


STAGES = (
    "analyze",
    "graph",
    "requirements",
    "spec",
    "implement",
    "preview",
    "verify",
    "report",
)
MAX_STAGE_ATTEMPTS = 3
RETRY_REASON_CODES = frozenset(
    {"environment_recovered", "independent_evidence_added", "review_feedback_applied"}
)
# Set by the automatic repair loop only. Kept out of the codes an operator can give.
AUTO_REPAIR_REASON = "auto_repair"
_SAVED_REASON_CODES = RETRY_REASON_CODES | {AUTO_REPAIR_REASON}
_AUTO_REPAIR_TABLE = "auto_repair_decisions"
# Every failed check ID of a BLOCK whose list in the history is cut off. Older versions ignore it.
_BLOCKED_CHECKS_TABLE = "blocked_failed_checks"
# Which Factory ran each attempt. Older versions ignore it, and attempts they made have no row.
_ATTEMPT_FACTORY_TABLE = "attempt_factory_versions"
UNKNOWN_FACTORY_VERSION = "unknown"
_FACTORY_VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+-]{0,63}\Z")
_AUTO_REPAIR_STOPS = {
    "attempts_exhausted": "the attempt limit was reached",
    "interrupted": "an attempt was interrupted",
    "same_artifact": "the repair produced an artifact that was already blocked",
    "review_unreadable": "the review findings cannot be given to the worker",
    "nothing_to_repair": "the review left nothing to repair",
    "no_progress": "no finding was resolved",
    "not_repairable": "an attempt failed in a way that repair cannot fix",
}

FAILURE_CLASS_CODES = frozenset(
    {
        "model_timeout",
        "response_contract",
        "edit_rejected",
        "control_path",
        "sensitive_path",
        "git_index_rejected",
        "git_tree_mismatch",
        "preview_start_failed",
        "snapshot_capacity_exceeded",
        "blocked_artifact_replay",
        "retry_reason_required",
        "requirement_evidence_path_mismatch",
        "start_point_mismatch",
        "issue_scope_incomplete",
        "unknown_check_id",
        "repository_test_failed",
        "repository_test_unavailable",
        "unknown",
    }
)


def _status_omission(item: dict[str, Any]) -> dict[str, Any]:
    """Keep file names for status, leaving out names that look like secrets."""
    paths = [
        path for path in item["paths"]
        if isinstance(path, str) and not sources._contains_obvious_secret(path)
    ]
    return {
        "reason": item["reason"],
        "count": item["count"],
        "paths": paths,
        "paths_truncated": item["paths_truncated"] or len(paths) < len(item["paths"]),
    }


def snapshot_capacity_record(value: Any) -> dict[str, int] | None:
    """Accept only bounded numeric evidence of a capacity refusal."""
    keys = {"total_bytes", "limit_bytes", "total_files", "limit_files"}
    if (
        not isinstance(value, dict) or set(value) != keys
        or any(type(value[k]) is not int or not 0 <= value[k] < 2**127 for k in keys)
        or value["limit_bytes"] < 1 or value["limit_files"] < 1
        or (value["total_bytes"] <= value["limit_bytes"]
            and value["total_files"] <= value["limit_files"])
    ):
        return None
    return {key: value[key] for key in ("total_bytes", "limit_bytes", "total_files", "limit_files")}


DETERMINISTIC_REFUSAL_CODES = frozenset({"edit_rejected", "unknown_check_id"})
_EDIT_REFUSAL_CHECKS = frozenset({
    "duplicate_full_path", "mixed_edit_types", "base_blob", "original_not_unique",
    "original_overlap", "range_invalid", "range_hash", "invalid_edit",
    "path_policy", "edit_validation", "no_effective_edit",
})
_IMPLEMENT_REVIEW_CHECKS = frozenset({
    "reviewed_proposed_edits", "self_host_path_scope", "scoped_delta_identity",
    "business_rule_plan_binding",
})
MAX_FAILURE_REFERENCE_IDS = 10
_MAX_FAILURE_REFERENCE_BYTES = 1_536
MAX_RISK_ROLLBACK_PLAN_BYTES = 8_192
_FAILURE_REFERENCE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,1023}\Z")
SCOPE_REASON_CODES = frozenset({
    "invalid_declaration", "unselected_declaration", "no_match",
    "unsafe_or_unavailable", "context_limit", "grant_boundary",
})
MAX_SCOPE_DIAGNOSTIC_PATHS = 20
_SCOPE_CREDENTIAL_RE = re.compile(
    r"github_pat_[A-Za-z0-9_]{10,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[a-z]-[A-Za-z0-9-]{10,}"
    r"|AIza[A-Za-z0-9_-]{20,}|A[KS]IA[0-9A-Z]{12,}|eyJ[A-Za-z0-9_-]{16,}"
    r"|(?<![A-Za-z])sk[-_](?:[A-Za-z0-9_-]{30,}|(?=[A-Za-z_-]*[0-9])[A-Za-z0-9_-]{16,})"
    r"|(?i:(?:key|token|secret|password|passwd|pwd|credentials?|authorization|cookie)[\"']?\s*[:=]\s*[^\s/])"
    r"|[^/\s:]+:[^/\s@]+@"
)
_SCOPE_BLANK_RE = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0"
    "\U00013441\U00013442\U00016fe4\U0001d159\U000e0100-\U000e01ef]"
)

_RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_REVISION_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_SPEC_REQUIREMENT_ID_RE = re.compile(r"REQ-[0-9]{3}\Z")
_SPEC_CRITERION_ID_RE = re.compile(r"AC-[0-9]{3}\Z")
_SPEC_CHECK_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_REQUIREMENT_ID_RE = re.compile(r"REQ-[0-9]{3}\Z")
_REQUIREMENT_EVIDENCE_ID_RE = re.compile(r"evc-[0-9a-f]{32}\Z")
REQUIREMENT_REPAIR_GAP_KINDS = frozenset(
    {
        "missing_behavior",
        "incorrect_behavior",
        "missing_constraint",
        "unsupported_claim",
        "ambiguous_requirement",
    }
)
MAX_REQUIREMENT_REPAIR_FINDINGS = MAX_REQUIREMENTS
MAX_REQUIREMENT_EVIDENCE_IDS = 128
MAX_REQUIREMENT_EVIDENCE_ROWS = MAX_REQUIREMENTS
MAX_REQUIREMENT_EVIDENCE_TEXT_BYTES = 4_096
_REQUIREMENT_REPAIR_HISTORY_FIELD = "requirement_repair"
_REQUIREMENT_EVIDENCE_TABLE = "requirement_candidate_evidence"
# What an implement BLOCK rejected, kept only for the next implementation attempt.
_IMPLEMENT_REJECTION_TABLE = "implement_rejected_candidate"
# What a worker said its earlier attempts relied on. Outside the state, so that older builds still read the run.
_PREMISE_TABLE = "premise_checks"
# The review's own items and its answers about earlier findings (at most 20).
MAX_IMPLEMENT_FINDINGS = MAX_REQUIREMENTS + 20
MAX_IMPLEMENT_FINDING_BYTES = 2_000
MAX_IMPLEMENT_CANDIDATE_FILES = 12
MAX_IMPLEMENT_CANDIDATE_BYTES = 256_000
# The failed check and output tail of a repository test, kept only for the next implementation attempt.
_TEST_FAILURE_TABLE = "implement_test_failure"
# The image and recipe with which the repository test passed on the unchanged base.
_TEST_BASELINE_TABLE = "repository_test_baseline"
# Why an attempt of any stage but implement was blocked, for the operator. Only the requirements
# and spec workers receive it on a retry.
_REVIEW_NOTES_TABLE = "blocked_review_notes"
# Findings that did not block, in a run created with --review-advisories. Private, and never sent to a model.
_REVIEW_ADVISORIES_TABLE = "review_advisories"
_REVIEW_ADVISORIES_RECORD_VERSION = 1
ADVISORY_STAGES = ("requirements", "spec", "implement")
MAX_REVIEW_ADVISORIES_PER_REVIEW = 10
# One attempt holds the advisories of at most three reviews: the first, its evidence follow-up and the
# second change-risk review.
MAX_ATTEMPT_ADVISORIES = 3 * MAX_REVIEW_ADVISORIES_PER_REVIEW
MAX_ADVISORY_TEXT_CHARS = 500
MAX_ADVISORY_REASON_CHARS = 300
MAX_REVIEW_QUOTE_CHARS = 300
MAX_REVIEW_EXPLANATION_CHARS = 500
SPEC_REPAIR_GAP_KINDS = (
    "missing_scenario",
    "precondition_mismatch",
    "trigger_mismatch",
    "outcome_mismatch",
    "requirement_link_mismatch",
    "check_observation_mismatch",
)
MAX_SPEC_REPAIR_FINDINGS = 32
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_PREFETCH_AUDIT_PREFIX = "learned_prefetch_audit_json:"
_EVIDENCE_ID_RE = re.compile(r"ev-[0-9a-f]{56}\Z")
_IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_RECOVERY_REASONS = {
    "candidate_revision_required": "candidate_regression",
    "retry_environment": "temporary_environment_failure",
    "unknown": "insufficient_verification_evidence",
}
_GITHUB_ISSUE_URL_RE = re.compile(
    r"https://github\.com/"
    r"(?P<owner>[A-Za-z0-9][A-Za-z0-9_.-]*)/"
    r"(?P<repo>[A-Za-z0-9][A-Za-z0-9_.-]*)/issues/"
    r"(?P<number>[0-9]+)\Z"
)
_SCHEMA_VERSION = 1
_SELF_HOST_SCHEMA_VERSION = 2
_DB_NAME = "state.sqlite3"
_BUSY_TIMEOUT_MS = 30_000
_MAX_CAUSE_LENGTH = 1_000
_STAGE_LEASE_SECONDS = 180
_STAGE_HEARTBEAT_SECONDS = 30
_MAX_RENEWAL_FAILURES = 10_000
_MAX_REVIEW_IDS = retry_policy.SAVED_ID_LIMIT
# Current maximum is 264 (verify): 100 configured checks, 98 regression reruns,
# 40 acceptance criteria, 10 business rules, 8 scoped checks, 3 categories and
# 5 identity checks. Keep headroom so every emitted check identifier is saved.
MAX_REVIEW_CHECK_IDS = 320
# The reviewer's ID list is cut to this size. It stays at 256: the cut is part of a
# saved graph recheck, and older versions refuse a longer list.
MAX_FEEDBACK_REGISTRY_IDS = 256
_REVIEW_FEEDBACK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
_REVIEW_CHECK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,79}\Z")
_REVIEW_HISTORY_FIELDS = frozenset(
    {
        "reviewer_verdict",
        "checks_verdict",
        "stop_source",
        "reason_code",
        "feedback_ids",
        "failed_check_ids",
        "emitted_check_ids",
    }
)
_REVIEW_HISTORY_EXTENDED_FIELDS = frozenset({"feedback_status", "feedback_registry"})
_FEEDBACK_PROVENANCE_CODES = frozenset(
    {
        "approved_acceptance",
        "approved_requirement",
        "candidate_acceptance",
        "candidate_edit",
        "candidate_requirement",
        "deterministic_check",
        "pinned_graph",
        "pinned_source",
        "reviewed_edit",
        "operator_recipe",
    }
)
_REVIEW_METADATA_MARKERS = frozenset(
    {"reviewer_verdict", "checks_verdict", "stop_source", "reviewer_feedback_ids"}
)
_REVIEW_HISTORY_REASON_CODES = frozenset(
    {
        "none",
        "insufficient_context",
        "requirement_mismatch",
        "missing_acceptance_mapping",
        "unsafe_edit",
        "branch_mismatch",
        "snapshot_mismatch",
        "failed_check",
        "report_mismatch",
        "analysis_evidence_mismatch",
        "other",
        "stage_inapplicable",
    }
)
_GRAPH_RECHECK_PENDING_FIELDS = frozenset(
    {
        "run_id",
        "stage",
        "attempt",
        "artifact_sha256",
        "registry_sha256",
        "ids",
        "excluded_session_sha256",
    }
)
_GRAPH_RECHECK_AUDIT_FIELDS = frozenset(
    {
        "ids",
        "dispositions",
        "excluded_session_sha256",
        "reviewer_session_sha256",
        "reviewer_evidence_sha256",
    }
)
_GRAPH_RECHECK_DISPOSITIONS = frozenset({"cleared", "confirmed", "unresolved"})
_GRAPH_RECHECK_CONTEXT: ContextVar[dict[str, Any] | None] = ContextVar(
    "factory_graph_recheck_context", default=None
)


class StateError(ValueError):
    """Raised when a run state is invalid or a stage gate is not satisfied."""


class StageOwnershipLostError(StateError):
    """Raised when an attempt no longer owns its stage; its result is discarded."""


@dataclass
class _StageRetry:
    """Per-call receipt for one persisted transient-failure retry."""

    expected_timeout_attempt: int | None = None
    finalized_timeout_attempt: int | None = None


class BlockedArtifactReplayError(StateError):
    """Raised when an earlier terminal BLOCK covers the same stable artifact."""

    factory_failure_class = "blocked_artifact_replay"

    def __init__(self, artifact_digest: str, stable_digest: str):
        super().__init__("The same stage artifact was already blocked; start a fresh run or change it")
        self.factory_artifact_sha256 = artifact_digest
        self.factory_stable_artifact_sha256 = stable_digest


class ReviewUnreadError(StateError):
    """Raised when the verdict of an earlier review of the stage is unknown."""

    def __init__(self, stage: str):
        super().__init__(
            f"The answer of an earlier {stage} review could not be read in full. Its verdict is unknown and may "
            f"have been BLOCK. This run stays stopped. A new run {UNREAD_NOT_SETTLED}")
        # The CLI may show this text. It has no run data.
        self.notice = str(self) if stage in {*STAGES, "Issue triage"} else str(ReviewUnreadError("Issue triage"))


class RetryReasonRequiredError(StateError):
    """Raised when a changed artifact is retried without an operator reason."""

    factory_failure_class = "retry_reason_required"

    def __init__(self, artifact_digest: str, stable_digest: str):
        super().__init__("A fixed operator retry reason is required after a BLOCK")
        self.factory_artifact_sha256 = artifact_digest
        self.factory_stable_artifact_sha256 = stable_digest


_LOCAL_STAGE_LOCKS: dict[Path, threading.Lock] = {}
_LOCAL_STAGE_LOCKS_GUARD = threading.Lock()


class AutoRepairStopped(StateError):
    """Raised when automatic repair of a stage stops. No attempt is consumed by this."""

    def __init__(self, stage: str, code: str):
        super().__init__(
            f"Automatic repair of {stage} stopped ({code}): {_AUTO_REPAIR_STOPS[code]}. "
            "Revisit the premise (issue, earlier stages); read `factory review-notes`.")
        self.code = code
        # The CLI may show this text. It has no run data beyond the stage name.
        self.notice = str(self)


class _RunFileLock:
    """Cross-process run lock paired with a same-process thread lock."""

    def __init__(self, path: Path):
        self.path = path
        self.local: threading.Lock | None = None
        self.descriptor: int | None = None
        with _LOCAL_STAGE_LOCKS_GUARD:
            self.local = _LOCAL_STAGE_LOCKS.setdefault(path, threading.Lock())

    def __enter__(self) -> "_RunFileLock":
        assert self.local is not None
        if not self.local.acquire(timeout=_BUSY_TIMEOUT_MS / 1_000):
            raise StateError("Another stage attempt already owns this run")
        try:
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            flags |= getattr(os, "O_CLOEXEC", 0)
            self.descriptor = os.open(self.path, flags, 0o600)
            info = os.fstat(self.descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise StateError("Run ownership lock is invalid")
            if os.name == "nt":
                import msvcrt

                os.lseek(self.descriptor, 0, os.SEEK_SET)
                if os.fstat(self.descriptor).st_size == 0:
                    os.write(self.descriptor, b"0")
                    os.lseek(self.descriptor, 0, os.SEEK_SET)
                deadline = time.monotonic() + _BUSY_TIMEOUT_MS / 1_000
                while True:
                    try:
                        msvcrt.locking(self.descriptor, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.025)
            else:
                import fcntl

                deadline = time.monotonic() + _BUSY_TIMEOUT_MS / 1_000
                while True:
                    try:
                        fcntl.flock(self.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.025)
            return self
        except (BlockingIOError, OSError) as exc:
            self._close()
            raise StateError("Another stage attempt already owns this run") from exc
        except Exception:
            self._close()
            raise

    def _close(self) -> None:
        if self.descriptor is not None:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(self.descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(self.descriptor, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self.descriptor, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self.descriptor)
            except OSError:
                pass
            self.descriptor = None
        if self.local is not None and self.local.locked():
            self.local.release()

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self._close()


class _LeaseHeartbeat:
    """Renew an attempt lease while its callbacks run outside SQLite locks."""

    def __init__(self, store: "Store", run_id: str, stage: str, token: str):
        self.store = store
        self.run_id = run_id
        self.stage = stage
        self.token = token
        self.stopped = threading.Event()
        self.lost = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> "_LeaseHeartbeat":
        self.thread.start()
        self.reset_token = STOP_REQUESTED.set(self.lost)
        return self

    def _run(self) -> None:
        while not self.stopped.wait(_STAGE_HEARTBEAT_SECONDS):
            try:
                self.store._renew_attempt(self.run_id, self.stage, self.token)
            except StageOwnershipLostError:
                # Another owner replaced the lease. Renewal can never succeed
                # again, and finalization rejects this attempt's token. Stop a
                # model call in progress, because its result would be discarded.
                self.lost.set()
                return
            except Exception:
                # A transient failure (for example a busy database) must not end
                # renewal for the rest of a long model call. Finalization still
                # checks the fencing token, and the OS lock is still held.
                failures = self.store._renewal_failures
                failures[self.token] = min(failures.get(self.token, 0) + 1, _MAX_RENEWAL_FAILURES)
                continue

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        STOP_REQUESTED.reset(self.reset_token)
        self.stopped.set()
        self.thread.join(timeout=_STAGE_HEARTBEAT_SECONDS + 1)


def _json_text(value: Any, *, sort_keys: bool) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=sort_keys,
        )
    except (TypeError, ValueError) as exc:
        raise StateError(f"Value is not valid JSON data: {exc}") from exc


def _json_bytes(value: Any) -> bytes:
    return _json_text(value, sort_keys=True).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_json_bytes(value)).hexdigest()


def _valid_edit_check(check: Any, positions: Any, count: int) -> bool:
    if not isinstance(check, str) or check not in _EDIT_REFUSAL_CHECKS:
        return False
    if check != "duplicate_full_path":
        return positions == []
    return (
        isinstance(positions, list) and len(positions) == 2
        and all(type(i) is int for i in positions)
        and 1 <= positions[0] < positions[1] <= count
    )


def edit_refusal_metadata(edits: Any, check: Any, positions: tuple[int, ...]) -> dict[str, Any] | None:
    """Discard the rejected proposal. It is never a candidate for replay."""
    if (
        not isinstance(edits, list) or not 1 <= len(edits) <= 100
        or not _valid_edit_check(check, list(positions), len(edits))
    ):
        return None
    try:
        digest = _digest(edits)
    except (StateError, UnicodeError):
        return None
    return {"check": check, "positions": list(positions), "count": len(edits), "rejected_sha256": digest}


def _bound_edit_refusal(
    state: dict[str, Any], entry: dict[str, Any], metadata: Any
) -> dict[str, Any] | None:
    """Bind only a pre-review validation refusal to the owned implementation attempt."""
    if (
        entry.get("status") != "failed" or entry.get("failure_class") != "edit_rejected"
        or "started_at_ms" not in entry
        or any(key.startswith("candidate_") for key in entry)
        or not isinstance(metadata, dict)
        or type(metadata.get("count")) is not int or not 1 <= metadata["count"] <= 100
        or not _valid_edit_check(metadata.get("check"), metadata.get("positions"), metadata["count"])
        or not isinstance(metadata.get("rejected_sha256"), str)
        or not _SHA256_RE.fullmatch(metadata["rejected_sha256"])
    ):
        return None
    record = {key: metadata[key] for key in ("check", "positions", "count", "rejected_sha256")}
    record["binding_sha256"] = _digest([
        state["run_id"], state["revision"], "implement", entry["attempt"], "edit_rejected", record
    ])
    return record


def public_implement_diagnostic(
    stage: dict[str, Any], mapping: Any, checks: Any, refusal: Any
) -> dict[str, Any] | None:
    """Rebuild the latest diagnostic from bounded status fields, including at the CLI."""
    attempt = stage.get("attempts")
    history = stage.get("history")
    if (
        type(attempt) is not int or not 1 <= attempt <= MAX_STAGE_ATTEMPTS
        or not isinstance(history, list) or len(history) != attempt
        or any(
            not isinstance(row, dict) or type(row.get("attempt")) is not int
            or row["attempt"] != index or row.get("status") not in ("failed", "blocked", "interrupted")
            for index, row in enumerate(history, 1)
        )
        or history[-1]["status"] != stage.get("status")
    ):
        return None
    latest = history[-1]
    review = stage.get("review")
    if latest["status"] == "failed":
        if (
            latest.get("failure_class") != "edit_rejected" or stage.get("failure_class") != "edit_rejected"
            or review is not None or not isinstance(refusal, dict)
            or not _valid_edit_check(refusal.get("check"), refusal.get("positions"), 100)
        ):
            return None
        return {
            "attempt": attempt, "kind": "edit_rejected",
            "check": refusal["check"], "positions": list(refusal["positions"]),
        }

    # A reviewer assessment is distinct from a deterministic check failure.
    if (
        latest["status"] != "blocked"
        or not isinstance(mapping, dict) or mapping.get("approval") != "approved"
        or not isinstance(mapping.get("requirements"), list)
        or not isinstance(review, dict) or review.get("verdict") != "BLOCK"
        or review.get("reviewer_verdict") != "BLOCK"
        or review.get("reason_code") != "requirement_mismatch"
        or review.get("feedback_status") != "identified"
        or not isinstance(checks, list) or not 1 <= len(checks) <= len(_IMPLEMENT_REVIEW_CHECKS)
        or any(
            not isinstance(item, dict) or type(item.get("passed")) is not bool
            or not isinstance(item.get("id"), str) or item["id"] not in _IMPLEMENT_REVIEW_CHECKS
            for item in checks
        )
    ):
        return None
    emitted = [item["id"] for item in checks]
    failed = [item["id"] for item in checks if not item["passed"]]
    feedback = review.get("feedback_ids")
    source = "both" if failed else "reviewer_only"
    if (
        emitted[0] != "reviewed_proposed_edits" or len(set(emitted)) != len(emitted)
        or latest.get("emitted_check_ids") != emitted or latest.get("failed_check_ids") != failed
        or review.get("checks_verdict") != ("BLOCK" if failed else "PASS")
        or review.get("stop_source") != source
        or any(latest.get(key) != review.get(key) for key in (
            "reason_code", "feedback_ids", "feedback_status", "reviewer_verdict", "checks_verdict", "stop_source"
        ))
        or not isinstance(feedback, list) or not 1 <= len(feedback) <= _MAX_REVIEW_IDS
        or any(not isinstance(item, str) or not _SPEC_CRITERION_ID_RE.fullmatch(item) for item in feedback)
        or len(set(feedback)) != len(feedback)
    ):
        return None
    rows = {}
    for position, row in enumerate(mapping["requirements"], 1):
        if (
            position > MAX_CRITERIA or not isinstance(row, dict)
            or not isinstance(row.get("criterion_id"), str)
            or not _SPEC_CRITERION_ID_RE.fullmatch(row["criterion_id"]) or row["criterion_id"] in rows
            or not isinstance(row.get("requirement_id"), str)
            or not _SPEC_REQUIREMENT_ID_RE.fullmatch(row["requirement_id"])
        ):
            return None
        rows[row["criterion_id"]] = {
            "position": position, "criterion_id": row["criterion_id"], "requirement_id": row["requirement_id"]
        }
    if any(identifier not in rows for identifier in feedback):
        return None
    return {
        "attempt": attempt, "kind": "requirement_mismatch", "source": source,
        "targets": [rows[identifier] for identifier in feedback], "failed_checks": failed,
    }


def verified_implement_diagnostic(
    state: dict[str, Any], stage: dict[str, Any], mapping: dict[str, Any]
) -> dict[str, Any] | None:
    """Require the saved attempt, proposal and review to agree before projecting status."""
    record = state["stages"]["implement"]
    history = record.get("history")
    if not isinstance(history, list) or not history or not isinstance(history[-1], dict):
        return None
    latest = history[-1]
    checks = state["checks"].get("implement")
    refusal = latest.get("edit_refusal")
    diagnostic = public_implement_diagnostic(stage, mapping, checks, refusal)
    if diagnostic is None:
        return None
    if diagnostic["kind"] == "edit_rejected":
        return diagnostic if _bound_edit_refusal(state, latest, refusal) == refusal else None

    review = state["reviews"]["implement"]
    prerequisites = latest.get("prerequisites")
    evidence = [
        item for item in state["evidence"]
        if item.get("stage") == "implement" and item.get("attempt") == latest["attempt"]
    ]
    registry = review.get("feedback_registry")
    if (
        not isinstance(prerequisites, dict)
        or any(
            state["stages"][name]["status"] != "passed"
            or prerequisites.get(name) != state["stages"][name].get("artifact_sha256")
            or prerequisites.get(name) != _digest(state["stages"][name].get("artifact"))
            for name in ("spec", "requirements")
        )
        or review.get("checks") != checks or _digest(review) != latest.get("review_sha256")
        or not isinstance(latest.get("artifact_sha256"), str)
        or not _SHA256_RE.fullmatch(latest["artifact_sha256"])
        or review.get("reviewer_feedback_ids") != latest.get("feedback_ids")
        or not isinstance(registry, list) or latest.get("feedback_registry") != registry
        or any(
            [item["provenance"] for item in registry if item["id"] == identifier] != ["approved_acceptance"]
            for identifier in latest["feedback_ids"]
        )
        or len(evidence) != 1 or evidence[0].get("session_id") != review.get("session_id")
        or evidence[0].get("items") != review.get("evidence")
        or [item for item in review.get("evidence", []) if item.startswith("artifact_sha256:")]
        != [f"artifact_sha256:{latest.get('artifact_sha256')}"]
    ):
        return None
    return diagnostic


def requirement_evidence_catalog_digest(evidence_ids: list[str]) -> str:
    """Return the digest used to bind the sorted host-issued evidence ID catalog."""
    normalized = _normalized_requirement_evidence_ids(evidence_ids)
    return _digest(normalized)


def _normalized_requirement_evidence_ids(value: Any) -> list[str]:
    if (
        not isinstance(value, list)
        or len(value) > MAX_REQUIREMENT_EVIDENCE_IDS
        or any(
            not isinstance(item, str) or not _REQUIREMENT_EVIDENCE_ID_RE.fullmatch(item)
            for item in value
        )
        or value != sorted(set(value))
    ):
        raise StateError("Requirement evidence catalog IDs are invalid")
    return list(value)


def normalize_requirement_repair(value: Any) -> dict[str, Any]:
    """Validate the bounded, content-free requirements review evidence contract."""
    fields = {
        "input_sha256",
        "evidence_catalog_sha256",
        "evidence_ids",
        "findings",
    }
    if not isinstance(value, dict) or set(value) != fields:
        raise StateError("Requirement repair metadata is invalid")
    for field in ("input_sha256", "evidence_catalog_sha256"):
        digest = value.get(field)
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise StateError("Requirement repair digest is invalid")
    evidence_ids = _normalized_requirement_evidence_ids(value.get("evidence_ids"))
    findings = value.get("findings")
    if not isinstance(findings, list) or len(findings) > MAX_REQUIREMENT_REPAIR_FINDINGS:
        raise StateError("Requirement repair findings exceed the bound")
    normalized_findings: list[dict[str, Any]] = []
    seen_findings: set[tuple[str | None, str | None, str]] = set()
    for finding in findings:
        if not isinstance(finding, dict) or set(finding) != {
            "requirement_id",
            "evidence_id",
            "gap_kind",
        }:
            raise StateError("Requirement repair finding is invalid")
        requirement_id = finding.get("requirement_id")
        evidence_id = finding.get("evidence_id")
        gap_kind = finding.get("gap_kind")
        if requirement_id is not None and (
            not isinstance(requirement_id, str)
            or not _REQUIREMENT_ID_RE.fullmatch(requirement_id)
        ):
            raise StateError("Requirement repair finding ID is invalid")
        if evidence_id is not None and (
            not isinstance(evidence_id, str)
            or not _REQUIREMENT_EVIDENCE_ID_RE.fullmatch(evidence_id)
            or evidence_id not in evidence_ids
        ):
            raise StateError("Requirement repair evidence ID is invalid")
        if not isinstance(gap_kind, str) or gap_kind not in REQUIREMENT_REPAIR_GAP_KINDS:
            raise StateError("Requirement repair gap kind is invalid")
        key = (requirement_id, evidence_id, gap_kind)
        if key in seen_findings:
            raise StateError("Requirement repair findings contain duplicates")
        seen_findings.add(key)
        normalized_findings.append(
            {
                "requirement_id": requirement_id,
                "evidence_id": evidence_id,
                "gap_kind": gap_kind,
            }
        )
    return {
        "input_sha256": value["input_sha256"],
        "evidence_catalog_sha256": value["evidence_catalog_sha256"],
        "evidence_ids": evidence_ids,
        "findings": normalized_findings,
    }


def _requirement_repair_eligible(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and entry.get("status") == "blocked"
        and entry.get("reviewer_verdict") == "BLOCK"
        and entry.get("checks_verdict") == "PASS"
        and entry.get("stop_source") == "reviewer_only"
        and entry.get("reason_code") == "requirement_mismatch"
        and entry.get("failed_check_ids") == []
        and type(entry.get("attempt")) is int
        and 1 <= entry["attempt"] <= MAX_STAGE_ATTEMPTS
        and isinstance(entry.get("artifact_sha256"), str)
        and _SHA256_RE.fullmatch(entry["artifact_sha256"]) is not None
        and isinstance(entry.get("review_sha256"), str)
        and _SHA256_RE.fullmatch(entry["review_sha256"]) is not None
    )


def requirement_repair_context(entry: Any) -> dict[str, Any] | None:
    """Return a verified public-safe projection for one eligible blocked attempt.

    Legacy attempts intentionally produce an unavailable context. The Store
    verifies the separate private row before marking a newly recorded context
    available to status or retry guidance.
    """
    if not _requirement_repair_eligible(entry):
        return None
    safe: dict[str, Any] = {
        "attempt": entry["attempt"],
        "input_sha256": None,
        "artifact_sha256": entry["artifact_sha256"],
        "review_sha256": entry["review_sha256"],
        "evidence_catalog_sha256": None,
        "evidence_ids": [],
        "findings": [],
        "candidate_rows_sha256": None,
        "binding_sha256": None,
        "available": False,
    }
    if _REQUIREMENT_REPAIR_HISTORY_FIELD not in entry:
        return safe
    value = entry.get(_REQUIREMENT_REPAIR_HISTORY_FIELD)
    fields = {
        "attempt",
        "input_sha256",
        "artifact_sha256",
        "review_sha256",
        "evidence_catalog_sha256",
        "evidence_ids",
        "findings",
        "candidate_rows_sha256",
        "binding_sha256",
        "available",
    }
    if not isinstance(value, dict) or set(value) != fields:
        return None
    if (
        value.get("attempt") != entry["attempt"]
        or value.get("artifact_sha256") != entry["artifact_sha256"]
        or value.get("review_sha256") != entry["review_sha256"]
        or type(value.get("available")) is not bool
    ):
        return None
    for field in (
        "input_sha256",
        "evidence_catalog_sha256",
        "candidate_rows_sha256",
        "binding_sha256",
    ):
        digest = value.get(field)
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            return None
    try:
        normalized = normalize_requirement_repair(
            {
                key: value[key]
                for key in (
                    "input_sha256",
                    "evidence_catalog_sha256",
                    "evidence_ids",
                    "findings",
                )
            }
        )
    except StateError:
        return None
    if normalized != {
        key: value[key]
        for key in (
            "input_sha256",
            "evidence_catalog_sha256",
            "evidence_ids",
            "findings",
        )
    }:
        return None
    safe.update(
        {
            **normalized,
            "candidate_rows_sha256": value["candidate_rows_sha256"],
            "binding_sha256": value["binding_sha256"],
            "available": value["available"],
        }
    )
    return safe


def _requirement_candidate_rows(artifact: Any) -> list[dict[str, str]]:
    """Keep only unique, bounded, secret-screened requirement ID/text pairs."""
    raw = artifact.get("requirements") if isinstance(artifact, dict) else None
    if not isinstance(raw, list) or len(raw) > MAX_REQUIREMENT_EVIDENCE_ROWS:
        return []
    counts: dict[str, int] = {}
    for item in raw:
        identifier = item.get("id") if isinstance(item, dict) else None
        if isinstance(identifier, str) and _REQUIREMENT_ID_RE.fullmatch(identifier):
            counts[identifier] = counts.get(identifier, 0) + 1
    rows: list[dict[str, str]] = []
    total_bytes = 0
    for item in raw:
        if not isinstance(item, dict):
            continue
        identifier = item.get("id")
        text_value = item.get("text")
        if (
            not isinstance(identifier, str)
            or counts.get(identifier) != 1
            or not isinstance(text_value, str)
            or not text_value.strip()
        ):
            continue
        try:
            encoded = text_value.encode("utf-8", "strict")
        except UnicodeEncodeError:
            continue
        if (
            len(encoded) > MAX_REQUIREMENT_EVIDENCE_TEXT_BYTES
            or total_bytes + len(encoded) > MAX_REQUIREMENT_EVIDENCE_ROWS * MAX_REQUIREMENT_EVIDENCE_TEXT_BYTES
            or sources._contains_obvious_secret(text_value)
        ):
            continue
        rows.append({"requirement_id": identifier, "text": text_value})
        total_bytes += len(encoded)
    return rows


def _bounded_candidate_edits(raw: Any) -> list[dict[str, Any]]:
    """The files of a candidate that is not applied, within the limits of what is kept of one."""
    edits: list[dict[str, Any]] = []
    total_bytes = 0
    for item in raw if isinstance(raw, list) else []:
        path = item.get("path") if isinstance(item, dict) else None
        content = item.get("content") if isinstance(item, dict) else None
        if not isinstance(path, str) or not (content is None or isinstance(content, str)):
            continue
        total_bytes += len((content or "").encode("utf-8", "replace"))
        if len(edits) == MAX_IMPLEMENT_CANDIDATE_FILES or total_bytes > MAX_IMPLEMENT_CANDIDATE_BYTES:
            break
        edits.append({"path": path, "content": content})
    return edits


def _implement_rejection_record(
    *,
    run_id: str,
    revision: str,
    attempt: int,
    artifact_sha256: str,
    review_sha256: str,
    artifact: Any,
    findings: Any,
) -> dict[str, Any]:
    """Bound and screen the rejected candidate and the reviewer's findings about it."""
    texts: list[str] = []
    for item in findings if isinstance(findings, list) else []:
        if len(texts) == MAX_IMPLEMENT_FINDINGS or not isinstance(item, str) or not item.strip():
            continue
        try:
            size = len(item.encode("utf-8", "strict"))
        except UnicodeEncodeError:
            continue
        if size <= MAX_IMPLEMENT_FINDING_BYTES and not sources._contains_obvious_secret(item):
            texts.append(item)
    edits = _bounded_candidate_edits(artifact.get("edits") if isinstance(artifact, dict) else None)
    record = {
        "run_id": run_id,
        "revision": revision,
        "attempt": attempt,
        "artifact_sha256": artifact_sha256,
        "review_sha256": review_sha256,
        "findings": texts,
        "edits": edits,
    }
    return {**record, "record_sha256": _digest(record)}


@functools.cache
def _factory_version() -> tuple[str, str]:
    """Return the version of this Factory and a digest of its modules, once per process. Never raises."""
    package = Path(__file__).parent
    version = digest = UNKNOWN_FACTORY_VERSION
    try:
        saved = json.loads((package.parent / "plugin.json").read_text(encoding="utf-8"))["version"]
        if _FACTORY_VERSION_RE.fullmatch(saved):
            version = saved
    except Exception:
        pass
    try:
        digest = _digest({
            path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in package.glob("*.py")
        })
    except Exception:
        pass
    return version, digest


def _bounded_review_texts(value: Any) -> list[str]:
    texts: list[str] = []
    for item in value if isinstance(value, list) else []:
        if len(texts) == MAX_IMPLEMENT_FINDINGS or not isinstance(item, str) or not item.strip():
            continue
        try:
            size = len(item.encode("utf-8", "strict"))
        except UnicodeEncodeError:
            continue
        if size <= MAX_IMPLEMENT_FINDING_BYTES and not sources._contains_obvious_secret(item):
            texts.append(item)
    return texts


def bounded_review_advisories(value: Any, limit: int) -> list[dict[str, str]]:
    """Cut and screen advisories. Screened like the text of a BLOCK: a credential drops the whole item."""
    items: list[dict[str, str]] = []
    for item in value if isinstance(value, list) else []:
        if len(items) >= limit:
            break
        text, reason = (item.get("text"), item.get("reason")) if isinstance(item, dict) else (None, None)
        if not isinstance(text, str) or not isinstance(reason, str):
            continue
        try:
            (text + reason).encode("utf-8", "strict")
        except UnicodeEncodeError:
            continue
        # Stripped and cut before the checks, so that a saved item passes this unchanged when it is read again.
        entry = {
            "text": text.strip()[:MAX_ADVISORY_TEXT_CHARS].rstrip(),
            "reason": reason.strip()[:MAX_ADVISORY_REASON_CHARS].rstrip(),
        }
        # Both the whole and the cut text: a cut can make a value look like a credential.
        if any(sources._contains_obvious_secret(value) for value in (text, reason, *entry.values())):
            continue
        if entry["text"] and entry not in items:
            items.append(entry)
    return items


def _review_advisories_record(
    *, run_id: str, revision: str, stage: str, attempt: int, artifact_sha256: str,
    review_sha256: str, advisories: list[dict[str, str]],
) -> dict[str, Any]:
    record = {
        "run_id": run_id,
        "revision": revision,
        "stage": stage,
        "attempt": attempt,
        "artifact_sha256": artifact_sha256,
        "review_sha256": review_sha256,
        "advisories": advisories,
    }
    return {**record, "record_sha256": _digest(record)}


def _review_notes_record(
    *,
    run_id: str,
    revision: str,
    stage: str,
    attempt: int,
    artifact_sha256: str,
    review_sha256: str,
    artifact: Any,
    notes: Any,
) -> dict[str, Any]:
    """Bound and screen why one attempt was blocked."""
    notes = notes if isinstance(notes, dict) else {}
    findings: list[dict[str, Any]] = []
    raw = notes.get("findings")
    for item in raw if isinstance(raw, list) else []:
        if len(findings) == MAX_REQUIREMENT_REPAIR_FINDINGS or not isinstance(item, dict):
            break
        # Too long text is cut, and never refuses the review that carried it.
        quote, explanation = item.get("quote"), item.get("explanation")
        if isinstance(quote, str):
            if sources._contains_obvious_secret(quote):
                item = {**item, "quote": None, "quote_status": "none", "location": None}
            else:
                item = {**item, "quote": quote[:MAX_REVIEW_QUOTE_CHARS]}
        if isinstance(explanation, str):
            item = {
                **item,
                "explanation": None if sources._contains_obvious_secret(explanation)
                else explanation[:MAX_REVIEW_EXPLANATION_CHARS],
            }
        findings.append(item)
    record = {
        "run_id": run_id,
        "revision": revision,
        "stage": stage,
        "attempt": attempt,
        "artifact_sha256": artifact_sha256,
        "review_sha256": review_sha256,
        "input_sha256": notes.get("input_sha256"),
        "notes": _bounded_review_texts(notes.get("notes")),
        "findings": findings,
        "requirements": _requirement_candidate_rows(artifact) if stage == "requirements" else [],
    }
    if stage == "requirements":
        candidate = artifact.get("requirements") if isinstance(artifact, dict) else None
        record["requirement_count"] = len(candidate) if isinstance(candidate, list) else 0
        record["requirement_limit"] = MAX_REQUIREMENT_EVIDENCE_ROWS
    return {**record, "record_sha256": _digest(record)}


def _same_gap(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Tell whether two findings of consecutive reviews point at the same gap."""
    if left.get("gap_kind") != right.get("gap_kind"):
        return False
    first, second = left.get("location"), right.get("location")
    if first and second:
        return (
            (first["source"], first.get("comment_id")) == (second["source"], second.get("comment_id"))
            and first["char_start"] < second["char_end"]
            and second["char_start"] < first["char_end"]
        )
    if first or second:
        return False
    if "quote" in left:
        # Requirement IDs are renumbered between requirements attempts, so compare text.
        for key in ("quote", "requirement_text"):
            values = (left.get(key), right.get(key))
            if any(values):
                return all(values) and " ".join(values[0].split()) == " ".join(values[1].split())
        return False
    keys = ("requirement_id", "criterion_id", "check_id")
    return bool(left.get("requirement_id")) and all(left.get(key) == right.get(key) for key in keys)


def _review_changes(item: dict[str, Any], later: dict[str, Any]) -> dict[str, Any]:
    """Compare one blocked attempt with the next attempt that was reviewed."""
    changes: dict[str, Any] = {"attempt": later["attempt"], "status": later["status"]}
    before, after = item.get("requirements"), later.get("requirements")
    if before and after:
        old, new = [row["text"] for row in before], [row["text"] for row in after]
        changes["requirements_added"] = [text for text in new if text not in old]
        changes["requirements_removed"] = [text for text in old if text not in new]
    # A later BLOCK that listed no findings says nothing about the earlier ones.
    previous, current = item.get("findings") or [], later.get("findings") or []
    changes["findings_compared"] = bool(previous) and (later["status"] == "passed" or bool(current))
    if changes["findings_compared"]:
        changes["findings_repeated"] = [f for f in previous if any(_same_gap(f, g) for g in current)]
        changes["findings_no_longer_reported"] = [
            f for f in previous if not any(_same_gap(f, g) for g in current)
        ]
        changes["findings_new"] = [g for g in current if not any(_same_gap(f, g) for f in previous)]
    return changes


def _validated_requirement_candidate_rows(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_REQUIREMENT_EVIDENCE_ROWS:
        raise StateError("Requirement evidence integrity check failed")
    rows: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    total_bytes = 0
    for item in value:
        if (
            not isinstance(item, dict)
            or set(item) != {"requirement_id", "text"}
            or not isinstance(item.get("requirement_id"), str)
            or not _REQUIREMENT_ID_RE.fullmatch(item["requirement_id"])
            or item["requirement_id"] in seen_ids
            or not isinstance(item.get("text"), str)
            or not item["text"].strip()
        ):
            raise StateError("Requirement evidence integrity check failed")
        text_value = item["text"]
        try:
            encoded = text_value.encode("utf-8", "strict")
        except UnicodeEncodeError as exc:
            raise StateError("Requirement evidence integrity check failed") from exc
        if (
            len(encoded) > MAX_REQUIREMENT_EVIDENCE_TEXT_BYTES
            or total_bytes + len(encoded)
            > MAX_REQUIREMENT_EVIDENCE_ROWS * MAX_REQUIREMENT_EVIDENCE_TEXT_BYTES
            or sources._contains_obvious_secret(text_value)
        ):
            raise StateError("Requirement evidence integrity check failed")
        seen_ids.add(item["requirement_id"])
        rows.append({"requirement_id": item["requirement_id"], "text": text_value})
        total_bytes += len(encoded)
    return rows


def _requirement_binding_record(
    *,
    run_id: str,
    revision: str,
    issue_sha256: str,
    attempt: int,
    repair: dict[str, Any],
    artifact_sha256: str,
    review_sha256: str,
    candidate_rows: list[dict[str, str]],
) -> dict[str, Any]:
    base = {
        "run_id": run_id,
        "revision": revision,
        "issue_sha256": issue_sha256,
        "attempt": attempt,
        "input_sha256": repair["input_sha256"],
        "artifact_sha256": artifact_sha256,
        "review_sha256": review_sha256,
        "evidence_catalog_sha256": repair["evidence_catalog_sha256"],
        "evidence_ids": repair["evidence_ids"],
        "findings": repair["findings"],
        "candidate_rows_sha256": _digest(candidate_rows),
        "requirements": candidate_rows,
    }
    return {**base, "binding_sha256": _digest(base)}


def _requirement_repair_history_record(
    entry: dict[str, Any], binding: dict[str, Any], *, available: bool
) -> dict[str, Any]:
    return {
        "attempt": entry["attempt"],
        "input_sha256": binding["input_sha256"],
        "artifact_sha256": binding["artifact_sha256"],
        "review_sha256": binding["review_sha256"],
        "evidence_catalog_sha256": binding["evidence_catalog_sha256"],
        "evidence_ids": list(binding["evidence_ids"]),
        "findings": _copy_json(binding["findings"]),
        "candidate_rows_sha256": binding["candidate_rows_sha256"],
        "binding_sha256": binding["binding_sha256"],
        "available": available,
    }


def _spec_plan_digest(
    recipe_digest: str, acceptance_check_ids: list[str], rows: list[dict[str, Any]]
) -> str:
    return _digest(
        {
            "recipe_digest": recipe_digest,
            "acceptance_check_ids": acceptance_check_ids,
            "requirements": rows,
        }
    )


def spec_acceptance_mapping_projection(
    spec_artifact: Any, requirements_artifact: Any
) -> dict[str, Any] | None:
    """Project only validated REQ -> AC -> operator check IDs from a spec."""
    if not isinstance(spec_artifact, dict) or not isinstance(requirements_artifact, dict):
        return None
    raw_requirements = requirements_artifact.get("requirements")
    raw_criteria = spec_artifact.get("criteria")
    raw_checks = spec_artifact.get("configured_acceptance_check_ids")
    mapping_status = spec_artifact.get("acceptance_mapping_status")
    recipe_digest = spec_artifact.get("recipe_digest")
    if (
        not isinstance(raw_requirements, list)
        or not 1 <= len(raw_requirements) <= MAX_REQUIREMENTS
        or not isinstance(raw_criteria, list)
        or not 1 <= len(raw_criteria) <= MAX_CRITERIA
        or not isinstance(raw_checks, list)
        or len(raw_checks) > 100
        or not isinstance(mapping_status, str)
        or mapping_status not in {"evaluated", "unevaluated"}
    ):
        return None

    requirement_ids: list[str] = []
    for item in raw_requirements:
        identifier = item.get("id") if isinstance(item, dict) else None
        if (
            not isinstance(identifier, str)
            or not _SPEC_REQUIREMENT_ID_RE.fullmatch(identifier)
            or identifier in requirement_ids
        ):
            return None
        requirement_ids.append(identifier)

    check_ids: list[str] = []
    for identifier in raw_checks:
        if (
            not isinstance(identifier, str)
            or not _SPEC_CHECK_ID_RE.fullmatch(identifier)
            or identifier in check_ids
        ):
            return None
        check_ids.append(identifier)
    if check_ids != sorted(check_ids):
        return None

    if mapping_status == "evaluated":
        if (
            not isinstance(recipe_digest, str)
            or not _SHA256_RE.fullmatch(recipe_digest)
            or not check_ids
        ):
            return None
    elif recipe_digest is not None or check_ids:
        return None

    rows: list[dict[str, Any]] = []
    criterion_ids: list[str] = []
    covered_requirements: set[str] = set()
    unmapped_criteria: list[str] = []
    available = set(check_ids)
    for item in raw_criteria:
        if not isinstance(item, dict):
            return None
        criterion_id = item.get("id")
        requirement_id = item.get("requirement_id")
        mapped_checks = item.get("check_ids")
        if (
            not isinstance(criterion_id, str)
            or not _SPEC_CRITERION_ID_RE.fullmatch(criterion_id)
            or criterion_id in criterion_ids
            or not isinstance(requirement_id, str)
            or requirement_id not in requirement_ids
            or not isinstance(mapped_checks, list)
            or len(mapped_checks) > 100
        ):
            return None
        normalized_checks: list[str] = []
        for identifier in mapped_checks:
            if (
                not isinstance(identifier, str)
                or not _SPEC_CHECK_ID_RE.fullmatch(identifier)
                or identifier not in available
                or identifier in normalized_checks
            ):
                return None
            normalized_checks.append(identifier)
        if mapping_status == "evaluated" and available and not normalized_checks:
            return None
        if mapping_status == "unevaluated" and normalized_checks:
            return None
        criterion_ids.append(criterion_id)
        covered_requirements.add(requirement_id)
        if not normalized_checks:
            unmapped_criteria.append(criterion_id)
        rows.append(
            {
                "requirement_id": requirement_id,
                "criterion_id": criterion_id,
                "check_ids": normalized_checks,
            }
        )
    if not set(requirement_ids).issubset(covered_requirements):
        return None

    result = {
        "mapping_status": mapping_status,
        "plan_status": "bound" if mapping_status == "evaluated" else "not_assessed",
        "recipe_digest": recipe_digest,
        "plan_sha256": None,
        "acceptance_check_ids": check_ids,
        "requirements": rows,
        "unmapped_requirement_ids": [],
        "unmapped_criterion_ids": unmapped_criteria,
    }
    if mapping_status == "evaluated":
        assert isinstance(recipe_digest, str)
        result["plan_sha256"] = _spec_plan_digest(recipe_digest, check_ids, rows)
    return result


def _spec_repair_projection_rows(
    projection: Any,
) -> dict[tuple[str, str], list[str]] | None:
    """Validate the bounded recipe-bound mapping used by repair findings."""
    if not isinstance(projection, dict):
        return None
    checks = projection.get("acceptance_check_ids")
    rows = projection.get("requirements")
    recipe_digest = projection.get("recipe_digest")
    plan_digest = projection.get("plan_sha256")
    if (
        projection.get("mapping_status") != "evaluated"
        or projection.get("plan_status") != "bound"
        or not isinstance(recipe_digest, str)
        or not _SHA256_RE.fullmatch(recipe_digest)
        or not isinstance(plan_digest, str)
        or not _SHA256_RE.fullmatch(plan_digest)
        or not isinstance(checks, list)
        or not 1 <= len(checks) <= 100
        or any(not isinstance(item, str) or not _SPEC_CHECK_ID_RE.fullmatch(item) for item in checks)
        or len(checks) != len(set(checks))
        or checks != sorted(checks)
        or not isinstance(rows, list)
        or not 1 <= len(rows) <= MAX_CRITERIA
    ):
        return None
    available_checks = set(checks)
    by_pair: dict[tuple[str, str], list[str]] = {}
    covered_requirements: set[str] = set()
    criterion_ids: set[str] = set()
    projected_rows: list[dict[str, Any]] = []
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) != {"requirement_id", "criterion_id", "check_ids"}
            or not isinstance(row.get("requirement_id"), str)
            or not _SPEC_REQUIREMENT_ID_RE.fullmatch(row["requirement_id"])
            or not isinstance(row.get("criterion_id"), str)
            or not _SPEC_CRITERION_ID_RE.fullmatch(row["criterion_id"])
            or not isinstance(row.get("check_ids"), list)
            or not row["check_ids"]
            or len(row["check_ids"]) > 100
        ):
            return None
        pair = (row["requirement_id"], row["criterion_id"])
        mapped_checks = row["check_ids"]
        if (
            pair in by_pair
            or row["criterion_id"] in criterion_ids
            or any(
                not isinstance(item, str)
                or not _SPEC_CHECK_ID_RE.fullmatch(item)
                or item not in available_checks
                for item in mapped_checks
            )
            or len(mapped_checks) != len(set(mapped_checks))
        ):
            return None
        by_pair[pair] = list(mapped_checks)
        criterion_ids.add(row["criterion_id"])
        covered_requirements.add(row["requirement_id"])
        projected_rows.append(
            {
                "requirement_id": pair[0],
                "criterion_id": pair[1],
                "check_ids": list(mapped_checks),
            }
        )
    if not covered_requirements or projection.get("unmapped_requirement_ids") != []:
        return None
    if projection.get("unmapped_criterion_ids") != []:
        return None
    if _spec_plan_digest(recipe_digest, list(checks), projected_rows) != plan_digest:
        return None
    return by_pair


def normalize_spec_repair_findings(
    value: Any, projection: Any
) -> list[dict[str, Any]]:
    """Keep only bounded, ID-only findings proven against a recipe-bound spec map."""
    mapped_rows = _spec_repair_projection_rows(projection)
    if (
        mapped_rows is None
        or not isinstance(value, list)
        or not 1 <= len(value) <= MAX_SPEC_REPAIR_FINDINGS
    ):
        return []
    requirement_ids = {requirement_id for requirement_id, _ in mapped_rows}
    result: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for item in value:
        if not isinstance(item, dict) or set(item) != {
            "requirement_id", "criterion_id", "check_id", "gap_kind"
        }:
            return []
        requirement_id = item.get("requirement_id")
        criterion_id = item.get("criterion_id")
        check_id = item.get("check_id")
        gap_kind = item.get("gap_kind")
        if (
            not isinstance(requirement_id, str)
            or not _SPEC_REQUIREMENT_ID_RE.fullmatch(requirement_id)
            or requirement_id not in requirement_ids
            or not isinstance(gap_kind, str)
            or gap_kind not in SPEC_REPAIR_GAP_KINDS
        ):
            return []
        if gap_kind == "missing_scenario":
            if criterion_id is not None or check_id is not None:
                return []
        else:
            if (
                not isinstance(criterion_id, str)
                or not _SPEC_CRITERION_ID_RE.fullmatch(criterion_id)
                or (requirement_id, criterion_id) not in mapped_rows
            ):
                return []
            if gap_kind == "check_observation_mismatch":
                if (
                    not isinstance(check_id, str)
                    or not _SPEC_CHECK_ID_RE.fullmatch(check_id)
                    or check_id not in mapped_rows[(requirement_id, criterion_id)]
                ):
                    return []
            elif check_id is not None:
                return []
        normalized = {
            "requirement_id": requirement_id,
            "criterion_id": criterion_id,
            "check_id": check_id,
            "gap_kind": gap_kind,
        }
        key = (requirement_id, criterion_id, check_id, gap_kind)
        if key in seen:
            return []
        seen.add(key)
        result.append(normalized)
    return result


def safe_spec_repair_context(value: Any, attempt: Any) -> dict[str, Any] | None:
    """Revalidate and copy only the small, non-prose repair context schema."""
    expected_keys = {
        "attempt",
        "artifact_sha256",
        "review_sha256",
        "recipe_digest",
        "plan_sha256",
        "projection_sha256",
        "findings",
    }
    if (
        type(attempt) is not int
        or not 1 <= attempt <= MAX_STAGE_ATTEMPTS
        or not isinstance(value, dict)
        or set(value) != expected_keys
        or type(value.get("attempt")) is not int
        or value.get("attempt") != attempt
        or any(
            not isinstance(value.get(key), str)
            or not _SHA256_RE.fullmatch(value[key])
            for key in (
                "artifact_sha256",
                "review_sha256",
                "recipe_digest",
                "plan_sha256",
                "projection_sha256",
            )
        )
    ):
        return None
    raw_findings = value.get("findings")
    if (
        not isinstance(raw_findings, list)
        or not 1 <= len(raw_findings) <= MAX_SPEC_REPAIR_FINDINGS
    ):
        return None
    findings: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for item in raw_findings:
        if not isinstance(item, dict) or set(item) != {
            "requirement_id",
            "criterion_id",
            "check_id",
            "gap_kind",
            "mapped_check_ids",
        }:
            return None
        requirement_id = item.get("requirement_id")
        criterion_id = item.get("criterion_id")
        check_id = item.get("check_id")
        gap_kind = item.get("gap_kind")
        mapped_checks = item.get("mapped_check_ids")
        if (
            not isinstance(requirement_id, str)
            or not _SPEC_REQUIREMENT_ID_RE.fullmatch(requirement_id)
            or not isinstance(gap_kind, str)
            or gap_kind not in SPEC_REPAIR_GAP_KINDS
            or not isinstance(mapped_checks, list)
            or len(mapped_checks) > 100
            or any(
                not isinstance(mapped, str) or not _SPEC_CHECK_ID_RE.fullmatch(mapped)
                for mapped in mapped_checks
            )
            or len(mapped_checks) != len(set(mapped_checks))
        ):
            return None
        if gap_kind == "missing_scenario":
            if criterion_id is not None or check_id is not None or mapped_checks:
                return None
        elif (
            not isinstance(criterion_id, str)
            or not _SPEC_CRITERION_ID_RE.fullmatch(criterion_id)
            or not mapped_checks
        ):
            return None
        if gap_kind == "check_observation_mismatch":
            if (
                not isinstance(check_id, str)
                or not _SPEC_CHECK_ID_RE.fullmatch(check_id)
                or check_id not in mapped_checks
            ):
                return None
        elif gap_kind != "missing_scenario" and check_id is not None:
            return None
        normalized = {
            "requirement_id": requirement_id,
            "criterion_id": criterion_id,
            "check_id": check_id,
            "gap_kind": gap_kind,
            "mapped_check_ids": list(mapped_checks),
        }
        key = (
            requirement_id,
            criterion_id,
            check_id,
            gap_kind,
            tuple(mapped_checks),
        )
        if key in seen:
            return None
        seen.add(key)
        findings.append(normalized)
    return {
        "attempt": attempt,
        "artifact_sha256": value["artifact_sha256"],
        "review_sha256": value["review_sha256"],
        "recipe_digest": value["recipe_digest"],
        "plan_sha256": value["plan_sha256"],
        "projection_sha256": value["projection_sha256"],
        "findings": findings,
    }


def spec_repair_context(entry: Any) -> dict[str, Any] | None:
    """Return verified ID-only repair context for one blocked spec history item."""
    if not isinstance(entry, dict):
        return None
    findings_present = "spec_repair_findings" in entry
    binding_present = "spec_repair_binding" in entry
    if not findings_present and not binding_present:
        return None
    if not findings_present or not binding_present:
        raise StateError("Specification repair finding and binding are incomplete")
    projection = entry.get("spec_mapping_projection")
    if (
        entry.get("status") != "blocked"
        or entry.get("reviewer_verdict") != "BLOCK"
        or entry.get("checks_verdict") != "PASS"
        or entry.get("stop_source") != "reviewer_only"
        or entry.get("reason_code") != "requirement_mismatch"
        or entry.get("failed_check_ids") != []
        or type(entry.get("attempt")) is not int
        or not 1 <= entry["attempt"] <= MAX_STAGE_ATTEMPTS
        or not isinstance(entry.get("artifact_sha256"), str)
        or not _SHA256_RE.fullmatch(entry["artifact_sha256"])
        or not isinstance(entry.get("review_sha256"), str)
        or not _SHA256_RE.fullmatch(entry["review_sha256"])
        or not isinstance(projection, dict)
        or set(projection)
        != {
            "schema_version",
            "approval",
            "attempt",
            "artifact_sha256",
            "projection_sha256",
            "mapping_status",
            "plan_status",
            "recipe_digest",
            "plan_sha256",
            "acceptance_check_ids",
            "requirements",
            "unmapped_requirement_ids",
            "unmapped_criterion_ids",
        }
        or type(projection.get("schema_version")) is not int
        or projection.get("schema_version") != 1
        or projection.get("approval") != "not_approved"
        or type(projection.get("attempt")) is not int
        or projection.get("attempt") != entry["attempt"]
        or projection.get("artifact_sha256") != entry["artifact_sha256"]
        or projection.get("mapping_status") != "evaluated"
        or projection.get("plan_status") != "bound"
    ):
        raise StateError("Specification repair source attempt is invalid")
    unsigned_projection = dict(projection)
    projection_sha256 = unsigned_projection.pop("projection_sha256", None)
    if (
        not isinstance(projection_sha256, str)
        or not _SHA256_RE.fullmatch(projection_sha256)
        or _digest(unsigned_projection) != projection_sha256
    ):
        raise StateError("Specification repair source projection digest is invalid")
    mapped_rows = _spec_repair_projection_rows(projection)
    normalized = normalize_spec_repair_findings(entry.get("spec_repair_findings"), projection)
    if not normalized or normalized != entry.get("spec_repair_findings"):
        raise StateError("Specification repair findings do not match the source mapping")
    binding = entry.get("spec_repair_binding")
    binding_keys = {
        "attempt",
        "artifact_sha256",
        "review_sha256",
        "recipe_digest",
        "plan_sha256",
        "projection_sha256",
        "findings_sha256",
    }
    if (
        not isinstance(binding, dict)
        or set(binding) != binding_keys
        or type(binding.get("attempt")) is not int
        or binding.get("attempt") != entry["attempt"]
        or binding.get("artifact_sha256") != entry["artifact_sha256"]
        or binding.get("review_sha256") != entry["review_sha256"]
        or binding.get("recipe_digest") != projection.get("recipe_digest")
        or binding.get("plan_sha256") != projection.get("plan_sha256")
        or binding.get("projection_sha256") != projection_sha256
        or not isinstance(binding.get("findings_sha256"), str)
        or not _SHA256_RE.fullmatch(binding["findings_sha256"])
        or binding.get("findings_sha256") != _digest(normalized)
        or mapped_rows is None
    ):
        raise StateError("Specification repair binding is invalid")
    findings = []
    for item in normalized:
        mapped_check_ids = (
            []
            if item["gap_kind"] == "missing_scenario"
            else list(mapped_rows[(item["requirement_id"], item["criterion_id"])])
        )
        findings.append({**item, "mapped_check_ids": mapped_check_ids})
    context = {
        "attempt": entry["attempt"],
        "artifact_sha256": entry["artifact_sha256"],
        "review_sha256": entry["review_sha256"],
        "recipe_digest": projection["recipe_digest"],
        "plan_sha256": projection["plan_sha256"],
        "projection_sha256": projection_sha256,
        "findings": findings,
    }
    safe = safe_spec_repair_context(context, entry["attempt"])
    if safe is None:
        raise StateError("Specification repair context failed its safe projection")
    return safe


def spec_acceptance_plan_digest(
    spec_artifact: Any, requirements_artifact: Any
) -> str | None:
    """Return the digest of a validated, recipe-bound spec acceptance plan."""
    projection = spec_acceptance_mapping_projection(
        spec_artifact, requirements_artifact
    )
    if not isinstance(projection, dict) or projection.get("mapping_status") != "evaluated":
        return None
    digest = projection.get("plan_sha256")
    return digest if isinstance(digest, str) and _SHA256_RE.fullmatch(digest) else None


def _build_blocked_spec_mapping_projection(
    artifact: Any,
    requirements_artifact: Any,
    review_checks: Any,
    *,
    attempt: int,
    artifact_digest: str,
) -> dict[str, Any] | None:
    """Retain a small unapproved ID trace for a BLOCK; never retain its artifact."""
    projection = spec_acceptance_mapping_projection(artifact, requirements_artifact)
    if (
        projection is None
        or projection["mapping_status"] != "evaluated"
        or type(attempt) is not int
        or attempt < 1
        or not isinstance(artifact_digest, str)
        or not _SHA256_RE.fullmatch(artifact_digest)
        or not isinstance(review_checks, list)
    ):
        return None
    by_id: dict[str, bool] = {}
    for item in review_checks:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or not isinstance(item.get("passed"), bool)
            or item["id"] in by_id
        ):
            return None
        by_id[item["id"]] = item["passed"]
    required = ["stable_acceptance_ids", "acceptance_test_mapping"]
    required.extend(
        f"coverage:{item['id']}"
        for item in requirements_artifact.get("requirements", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    )
    if any(by_id.get(identifier) is not True for identifier in required):
        return None
    result = {
        "schema_version": 1,
        "approval": "not_approved",
        "attempt": attempt,
        "artifact_sha256": artifact_digest,
        **projection,
    }
    result["projection_sha256"] = _digest(result)
    return result


def _validate_blocked_spec_mapping_projection(
    entry: dict[str, Any], value: Any, requirements_artifact: Any
) -> None:
    expected_fields = {
        "schema_version",
        "approval",
        "attempt",
        "artifact_sha256",
        "projection_sha256",
        "mapping_status",
        "plan_status",
        "recipe_digest",
        "plan_sha256",
        "acceptance_check_ids",
        "requirements",
        "unmapped_requirement_ids",
        "unmapped_criterion_ids",
    }
    if (
        not isinstance(value, dict)
        or set(value) != expected_fields
        or value.get("schema_version") != 1
        or value.get("approval") != "not_approved"
        or value.get("attempt") != entry.get("attempt")
        or value.get("artifact_sha256") != entry.get("artifact_sha256")
        or value.get("mapping_status") != "evaluated"
        or value.get("plan_status") != "bound"
        or not isinstance(value.get("recipe_digest"), str)
        or not _SHA256_RE.fullmatch(value["recipe_digest"])
        or not isinstance(value.get("plan_sha256"), str)
        or not _SHA256_RE.fullmatch(value["plan_sha256"])
        or not isinstance(value.get("projection_sha256"), str)
        or not _SHA256_RE.fullmatch(value["projection_sha256"])
    ):
        raise StateError("Blocked specification mapping projection is invalid")
    unsigned = dict(value)
    projection_digest = unsigned.pop("projection_sha256")
    if _digest(unsigned) != projection_digest:
        raise StateError("Blocked specification mapping projection digest is invalid")
    raw_requirements = (
        requirements_artifact.get("requirements")
        if isinstance(requirements_artifact, dict)
        else None
    )
    raw_checks = value.get("acceptance_check_ids")
    raw_rows = value.get("requirements")
    if (
        not isinstance(raw_requirements, list)
        or not 1 <= len(raw_requirements) <= MAX_REQUIREMENTS
        or not isinstance(raw_checks, list)
        or len(raw_checks) > 100
        or not isinstance(raw_rows, list)
        or not 1 <= len(raw_rows) <= MAX_CRITERIA
    ):
        raise StateError("Blocked specification mapping projection is unbounded")
    requirement_ids: list[str] = []
    for item in raw_requirements:
        identifier = item.get("id") if isinstance(item, dict) else None
        if (
            not isinstance(identifier, str)
            or not _SPEC_REQUIREMENT_ID_RE.fullmatch(identifier)
            or identifier in requirement_ids
        ):
            raise StateError("Blocked specification mapping requirement IDs are invalid")
        requirement_ids.append(identifier)
    check_ids: list[str] = []
    for identifier in raw_checks:
        if (
            not isinstance(identifier, str)
            or not _SPEC_CHECK_ID_RE.fullmatch(identifier)
            or identifier in check_ids
        ):
            raise StateError("Blocked specification mapping check IDs are invalid")
        check_ids.append(identifier)
    if check_ids != sorted(check_ids):
        raise StateError("Blocked specification mapping check IDs are not canonical")
    seen_criteria: set[str] = set()
    covered_requirements: set[str] = set()
    unmapped_criteria: list[str] = []
    for item in raw_rows:
        if (
            not isinstance(item, dict)
            or set(item) != {"requirement_id", "criterion_id", "check_ids"}
            or not isinstance(item.get("requirement_id"), str)
            or item["requirement_id"] not in requirement_ids
            or not isinstance(item.get("criterion_id"), str)
            or not _SPEC_CRITERION_ID_RE.fullmatch(item["criterion_id"])
            or item["criterion_id"] in seen_criteria
            or not isinstance(item.get("check_ids"), list)
            or len(item["check_ids"]) > 100
        ):
            raise StateError("Blocked specification mapping row is invalid")
        seen_criteria.add(item["criterion_id"])
        covered_requirements.add(item["requirement_id"])
        if not item["check_ids"]:
            unmapped_criteria.append(item["criterion_id"])
        seen_checks: set[str] = set()
        for identifier in item["check_ids"]:
            if (
                not isinstance(identifier, str)
                or not _SPEC_CHECK_ID_RE.fullmatch(identifier)
                or identifier not in check_ids
                or identifier in seen_checks
            ):
                raise StateError("Blocked specification mapping row check IDs are invalid")
            seen_checks.add(identifier)
        if check_ids and not item["check_ids"]:
            raise StateError("Blocked specification mapping row omits configured checks")
    if (
        not set(requirement_ids).issubset(covered_requirements)
        or value.get("unmapped_requirement_ids") != []
        or value.get("unmapped_criterion_ids") != unmapped_criteria
        or value.get("plan_sha256")
        != _spec_plan_digest(value["recipe_digest"], check_ids, raw_rows)
    ):
        raise StateError("Blocked specification mapping coverage is invalid")


def _rollback_plan_digest(value: Any) -> str:
    """Validate an operator-supplied rollback plan without persisting its text."""
    if not isinstance(value, str):
        raise StateError("An operator rollback plan is required for this change risk")
    normalized = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    try:
        raw = normalized.encode("utf-8", "strict")
    except UnicodeEncodeError as exc:
        raise StateError("Rollback plan must be valid bounded text") from exc
    if not raw or len(raw) > MAX_RISK_ROLLBACK_PLAN_BYTES:
        raise StateError("Rollback plan must be nonempty and within the size limit")
    if any(ord(char) < 32 and char not in "\n\t" for char in normalized):
        raise StateError("Rollback plan contains unsafe control characters")
    clauses = [
        part.strip()
        for part in re.split(r"[\n;.!?。！？]+", normalized)
        if len(part.strip()) >= 8
    ]
    if len(raw) < 32 or len(clauses) < 2:
        raise StateError("Rollback plan must describe a recovery action and a verification step")
    return hashlib.sha256(raw).hexdigest()


_VOLATILE_ARTIFACT_KEYS = frozenset(
    {
        "agent",
        "created_at",
        "docker_context",
        "duration_seconds",
        "elapsed_ms",
        "observed_url",
        "preview_auth",
        "request_settings",
        "runtime",
        "session_id",
        "snapshot_path",
        "timestamp",
        "updated_at",
    }
)


# Runs saved before check durations were excluded hold digests that include them.
_LEGACY_VOLATILE_ARTIFACT_KEYS = _VOLATILE_ARTIFACT_KEYS - {"duration_seconds"}


# Bounds of the read round trips of a run created with --workspace. Fixed before any model call.
MAX_WORKSPACE_ROUNDS = 3
MAX_WORKSPACE_PATHS_PER_ROUND = 8
MAX_WORKSPACE_TERMS_PER_ROUND = 4
MAX_WORKSPACE_ADDED_BYTES = 128_000
# Bounds of the static check runs of such a run. Also fixed before any model call.
MAX_WORKSPACE_FIX_ROUNDS = 2
MAX_WORKSPACE_CHECKS = 8
MAX_WORKSPACE_CHECK_SECONDS = 300
# Why the check runs of one attempt ended. None of these says that the candidate passed.
WORKSPACE_CHECK_STOP_REASONS = (
    "not_finished",
    "no_recipe",
    "no_static_checks",
    "risk_band",
    "snapshot_unavailable",
    "container_unavailable",
    "cleanup_unconfirmed",
    "check_unavailable",
    "no_failed_check",
    "time_limit",
    "round_limit",
    "fix_rejected",
    "no_change",
)
_WORKSPACE_CHECK_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_WORKSPACE_RECORD_VERSION = 1
_MAX_WORKSPACE_RECORD_PATHS = 256
_MAX_FAILED_CALL_SESSIONS = 4  # agents.MAX_OBSERVED_SESSIONS
WORKSPACE_REFUSAL_REASONS = (
    "invalid_path",
    "sensitive_path",
    "secret_content",
    "not_utf8_text",
    "not_in_pinned_text_files",
    "unavailable",
    "already_supplied",
    "byte_limit",
    "request_limit",
)


def workspace_checks_valid(value: Any) -> bool:
    """Check the record of the static check runs: IDs, exit codes and counts, never output."""
    if not isinstance(value, dict) or set(value) != {
        "stop_reason", "fix_rounds", "final_candidate_checked", "checks_not_run", "runs",
    }:
        return False
    runs = value["runs"]
    return (
        value["stop_reason"] in WORKSPACE_CHECK_STOP_REASONS
        and type(value["fix_rounds"]) is int and 0 <= value["fix_rounds"] <= MAX_WORKSPACE_FIX_ROUNDS
        and type(value["final_candidate_checked"]) is bool
        and type(value["checks_not_run"]) is int and value["checks_not_run"] >= 0
        and isinstance(runs, list) and len(runs) <= MAX_WORKSPACE_FIX_ROUNDS + 1
        and all(
            isinstance(run, list) and len(run) <= MAX_WORKSPACE_CHECKS
            and all(
                isinstance(item, dict) and set(item) == {"id", "exit_code", "timed_out"}
                and isinstance(item["id"], str) and _WORKSPACE_CHECK_ID_RE.fullmatch(item["id"])
                and (item["exit_code"] is None or type(item["exit_code"]) is int)
                and type(item["timed_out"]) is bool
                for item in run
            )
            for run in runs
        )
    )


def workspace_record_valid(value: Any) -> bool:
    """Check the content-free record of the files one implement attempt was given."""
    # "checks" is absent in a record of a build that only read files.
    if not isinstance(value, dict) or set(value) - {"checks"} != {
        "rounds", "supplied_paths", "added_bytes", "search_term_count", "refused",
        "worker_session_sha256",
    } or ("checks" in value and not workspace_checks_valid(value["checks"])):
        return False
    rounds, paths, refused = value["rounds"], value["supplied_paths"], value["refused"]
    sessions = value["worker_session_sha256"]
    return (
        type(rounds) is int and 0 <= rounds <= MAX_WORKSPACE_ROUNDS
        and isinstance(paths, list) and len(paths) <= _MAX_WORKSPACE_RECORD_PATHS
        and all(
            isinstance(path, str) and len(path) <= 1_024 and sources._safe_relative_path(path)
            and not sources._is_sensitive_path(path)
            for path in paths
        )
        and len(set(paths)) == len(paths)
        and type(value["added_bytes"]) is int
        and 0 <= value["added_bytes"] <= MAX_WORKSPACE_ADDED_BYTES
        and type(value["search_term_count"]) is int
        and 0 <= value["search_term_count"] <= MAX_WORKSPACE_ROUNDS * MAX_WORKSPACE_TERMS_PER_ROUND
        and isinstance(refused, dict)
        and all(
            reason in WORKSPACE_REFUSAL_REASONS and type(count) is int and count > 0
            for reason, count in refused.items()
        )
        # Every worker session of the attempt: one per call, and a broken last call may show more.
        and isinstance(sessions, list)
        and len(sessions) <= MAX_WORKSPACE_ROUNDS + MAX_WORKSPACE_FIX_ROUNDS + _MAX_FAILED_CALL_SESSIONS
        and all(isinstance(item, str) and _SHA256_RE.fullmatch(item) for item in sessions)
    )


def public_workspace_record(value: Any) -> dict[str, Any] | None:
    """Project a saved record for status: paths and counts, never contents or sessions."""
    if not workspace_record_valid(value):
        return None
    return {
        **({"checks": _copy_json(value["checks"])} if "checks" in value else {}),
        "read_rounds": value["rounds"],
        "supplied_paths": list(value["supplied_paths"]),
        "added_bytes": value["added_bytes"],
        "search_term_count": value["search_term_count"],
        "refused": dict(value["refused"]),
    }


def _stable_artifact_digest(value: Any, volatile: frozenset[str] = _VOLATILE_ARTIFACT_KEYS) -> str:
    """Hash artifact substance while excluding known execution metadata."""
    if isinstance(value, dict) and "edit_digest" in value and "workspace" in value:
        # What an implement worker read does not make the same edits a new candidate.
        value = {key: item for key, item in value.items() if key != "workspace"}
    return _digest(_stable_artifact_value(value, volatile))


def _accepted_stable_digests(value: Any) -> set[str]:
    """Return the current stable digest and the one that an older version saved."""
    return {_stable_artifact_digest(value), _stable_artifact_digest(value, _LEGACY_VOLATILE_ARTIFACT_KEYS)}


def _stable_artifact_value(value: Any, volatile: frozenset[str]) -> Any:
    if isinstance(value, dict):
        return {
            key: _stable_artifact_value(item, volatile)
            for key, item in value.items()
            if key not in volatile
        }
    if isinstance(value, list):
        return [_stable_artifact_value(item, volatile) for item in value]
    return value


def _copy_json(value: Any) -> Any:
    return json.loads(_json_text(value, sort_keys=False))


def _nonempty_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise StateError(f"{label} must be a nonempty string")
    return value


def review_unread(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("cause"), dict)
        and str(entry["cause"].get("message")).endswith(REVIEW_UNREAD)
    )


def refuse_unread_stages(state: dict[str, Any]) -> None:
    for name, stage in state["stages"].items():
        if any(map(review_unread, stage.get("history", []))):
            raise ReviewUnreadError(name)


def _cause(exc: BaseException) -> dict[str, str]:
    if _scope_error(exc) is not None:
        return {"type": "IssueScopeIncompleteError", "message": "Issue file scope is incomplete"}
    message = str(exc).strip() or type(exc).__name__
    return {
        "type": type(exc).__name__,
        "message": message[:_MAX_CAUSE_LENGTH],
    }


def _safe_scope_path(value: Any) -> bool:
    """Accept only displayable, non-sensitive repository-relative names."""
    if (
        not isinstance(value, str)
        or len(value) > 1_024
        or not sources._safe_relative_path(value)
        or sources._is_sensitive_path(value)
        or sources._contains_obvious_secret(value)
        or _SCOPE_CREDENTIAL_RE.search(value)
        or _SCOPE_BLANK_RE.search(value)
        or any(not char.isprintable() for char in value)
    ):
        return False
    parts = value.split("/")
    return (
        len(parts) <= 32
        and all(
            len(part) <= 255
            and not sources._windows_component_violations(part)
            and not sources._is_sensitive_path(part)
            and (part.casefold() == ".gitignore" or not part.casefold().startswith(".git"))
            for part in parts
        )
    )


def bounded_scope_diagnostic(value: Any) -> dict[str, Any] | None:
    """Project scope diagnostics to a fixed, bounded, credential-safe schema."""
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("reason_code"), str)
        or value["reason_code"] not in SCOPE_REASON_CODES
        or any(
            type(value.get(key)) is not int or not 0 <= value[key] <= 2_147_483_647
            for key in ("matched_count", "omitted_count")
        )
        or value["omitted_count"] > value["matched_count"]
        or not isinstance(value.get("omitted_paths"), list)
    ):
        return None
    paths: list[str] = []
    # Names outside a self-host grant must never be disclosed to the caller.
    candidates = [] if value["reason_code"] == "grant_boundary" else value["omitted_paths"]
    for path in candidates[:MAX_SCOPE_DIAGNOSTIC_PATHS]:
        if _safe_scope_path(path) and path not in paths:
            paths.append(path)
    if len(paths) > value["omitted_count"]:
        return None
    return {
        "reason_code": value["reason_code"],
        "matched_count": value["matched_count"],
        "omitted_count": value["omitted_count"],
        "omitted_paths": paths,
    }


def _scope_error(exc: BaseException) -> BaseException | None:
    for candidate in (exc, exc.__cause__):
        if candidate is not None and getattr(type(candidate), "factory_failure_class", None) == "issue_scope_incomplete":
            return candidate
    return None


def scope_diagnostic_from_error(exc: BaseException) -> dict[str, Any] | None:
    """Read a typed scope refusal through at most one workflow wrapper."""
    candidate = _scope_error(exc)
    return bounded_scope_diagnostic(getattr(candidate, "scope_diagnostic", None))


def _failure_class(exc: BaseException) -> str:
    """Return only a trusted fixed classification carried by a typed error."""
    value = getattr(type(exc), "factory_failure_class", None)
    if not isinstance(value, str):
        value = getattr(exc, "factory_failure_class", None)
    if not isinstance(value, str):
        value = getattr(exc, "reason_code", None)
    if scope_diagnostic_from_error(exc) is not None:
        return "issue_scope_incomplete"
    if value == "issue_scope_incomplete":
        return "unknown"
    return value if isinstance(value, str) and value in FAILURE_CLASS_CODES else "unknown"


def _stage_failure_class(exc: BaseException, stage: str) -> str:
    """Restrict evidence-bearing failures to the stages that can validate them."""
    failure_class = _failure_class(exc)
    if failure_class == "snapshot_capacity_exceeded" and (
        stage != "preview" or snapshot_capacity_record(getattr(exc, "snapshot_capacity", None)) is None
    ):
        return "unknown"
    if failure_class == "issue_scope_incomplete" and stage not in {"requirements", "implement"}:
        return "unknown"
    return failure_class


def _bounded_failure_reference_ids(value: Any) -> list[str]:
    """Keep only short, unique reference tokens from a typed deterministic refusal."""
    if not isinstance(value, (list, tuple)):
        return []
    result: list[str] = []
    seen: set[str] = set()
    total_bytes = 0
    for item in value:
        if (
            not isinstance(item, str)
            or len(item) > 1_024
            or _FAILURE_REFERENCE_ID_RE.fullmatch(item) is None
            or item in seen
        ):
            continue
        item_bytes = len(item.encode("ascii"))
        if total_bytes + item_bytes > _MAX_FAILURE_REFERENCE_BYTES:
            break
        seen.add(item)
        result.append(item)
        total_bytes += item_bytes
        if len(result) == MAX_FAILURE_REFERENCE_IDS:
            break
    return result


def _failure_reference_ids(exc: BaseException, failure_class: str) -> list[str] | None:
    if failure_class not in DETERMINISTIC_REFUSAL_CODES:
        return None
    references = _bounded_failure_reference_ids(
        getattr(exc, "factory_reference_ids", None)
    )
    return references or None


def _expected_stop_source(reviewer_verdict: str, checks_verdict: str) -> str:
    if reviewer_verdict == "BLOCK" and checks_verdict == "BLOCK":
        return "both"
    if reviewer_verdict == "BLOCK":
        return "reviewer_only"
    if checks_verdict == "BLOCK":
        return "deterministic_only"
    return "none"


def _bounded_review_ids(value: Any, label: str, *, limit: int = _MAX_REVIEW_IDS) -> list[str]:
    if not isinstance(value, list) or len(value) > limit:
        raise StateError(f"{label} must be a bounded list of identifiers")
    if any(not isinstance(item, str) or not _REVIEW_FEEDBACK_ID_RE.fullmatch(item) for item in value):
        raise StateError(f"{label} contains an invalid identifier")
    return list(value)


def _bounded_check_ids(value: Any, label: str, *, limit: int = _MAX_REVIEW_IDS) -> list[str]:
    if not isinstance(value, list) or len(value) > limit:
        raise StateError(f"{label} must be a bounded list of check IDs")
    if any(not isinstance(item, str) or not _REVIEW_CHECK_ID_RE.fullmatch(item) for item in value):
        raise StateError(f"{label} contains an invalid check ID")
    return list(value)


def _feedback_registry_record(value: Any, stage: str) -> list[dict[str, str]]:
    if not isinstance(value, list) or len(value) > MAX_FEEDBACK_REGISTRY_IDS:
        raise StateError(f"Feedback registry is invalid for stage {stage}")
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in value:
        if (
            not isinstance(item, dict)
            or set(item) != {"id", "provenance"}
            or not isinstance(item.get("id"), str)
            or not _REVIEW_CHECK_ID_RE.fullmatch(item["id"])
            or not isinstance(item.get("provenance"), str)
            or item["provenance"] not in _FEEDBACK_PROVENANCE_CODES
        ):
            raise StateError(f"Feedback registry entry is invalid for stage {stage}")
        pair = (item["id"], item["provenance"])
        if pair in seen:
            raise StateError(f"Feedback registry contains duplicates for stage {stage}")
        seen.add(pair)
        result.append({"id": pair[0], "provenance": pair[1]})
    if result != sorted(result, key=lambda entry: (entry["id"], entry["provenance"])):
        raise StateError(f"Feedback registry is not normalized for stage {stage}")
    return result


def _review_attempt_record(
    review: dict[str, Any],
    stage: str | None = None,
    spec_repair_projection: Any = None,
) -> dict[str, Any] | None:
    """Return the bounded independent/deterministic outcome saved for one attempt."""
    has_graph_recheck = "graph_recheck" in review
    if has_graph_recheck and stage != "graph":
        raise StateError("Graph recheck audit is only valid for the graph stage")
    present = _REVIEW_METADATA_MARKERS.intersection(review)
    if not present:
        if (
            has_graph_recheck
            or "spec_repair_findings" in review
            or _REQUIREMENT_REPAIR_HISTORY_FIELD in review
        ):
            raise StateError("Review audit requires complete review metadata")
        return None
    if present != _REVIEW_METADATA_MARKERS:
        raise StateError("Review attempt verdict metadata is incomplete")

    reviewer_verdict = review["reviewer_verdict"]
    checks_verdict = review["checks_verdict"]
    if (
        not isinstance(reviewer_verdict, str)
        or reviewer_verdict not in {"PASS", "BLOCK"}
        or not isinstance(checks_verdict, str)
        or checks_verdict not in {"PASS", "BLOCK"}
    ):
        raise StateError("Review attempt verdict metadata is invalid")
    stop_source = _expected_stop_source(reviewer_verdict, checks_verdict)
    if review["stop_source"] != stop_source or review.get("verdict") != (
        "PASS" if stop_source == "none" else "BLOCK"
    ):
        raise StateError("Review attempt stop source is inconsistent")

    reason_code = review.get("reason_code")
    if not isinstance(reason_code, str) or reason_code not in _REVIEW_HISTORY_REASON_CODES:
        raise StateError("Review attempt reason code is invalid")
    if (stop_source == "none") != (reason_code == "none"):
        raise StateError("Review attempt reason code is inconsistent")

    reviewer_feedback_ids = _bounded_review_ids(
        review.get("reviewer_feedback_ids"), "reviewer feedback IDs"
    )
    if reviewer_verdict == "PASS" and reviewer_feedback_ids:
        raise StateError("Passing reviewer must not include feedback IDs")
    checks = review.get("checks")
    if not isinstance(checks, list) or len(checks) > MAX_REVIEW_CHECK_IDS:
        raise StateError("Review attempt checks exceed the bound")
    emitted_check_ids: list[str] = []
    failed_check_ids: list[str] = []
    failed = False
    for item in checks:
        if not isinstance(item, dict) or type(item.get("passed")) is not bool:
            raise StateError("Review attempt check is invalid")
        identifier = item.get("id")
        if not isinstance(identifier, str) or not _REVIEW_CHECK_ID_RE.fullmatch(identifier):
            raise StateError("Review attempt check ID is invalid")
        if identifier not in emitted_check_ids:
            emitted_check_ids.append(identifier)
        if item["passed"] is False:
            failed = True
            if identifier not in failed_check_ids and len(failed_check_ids) < _MAX_REVIEW_IDS:
                failed_check_ids.append(identifier)
    expected_checks_verdict = "BLOCK" if failed else "PASS"
    if checks_verdict != expected_checks_verdict:
        raise StateError("Review attempt deterministic verdict is inconsistent")

    review_feedback_ids = _bounded_check_ids(
        review.get("feedback_ids", []), "review feedback IDs"
    )
    expected_feedback_ids = (
        failed_check_ids if reviewer_verdict == "PASS" else reviewer_feedback_ids
    )
    if review_feedback_ids != expected_feedback_ids:
        raise StateError("Review attempt feedback IDs are inconsistent")
    result = {
        "reviewer_verdict": reviewer_verdict,
        "checks_verdict": checks_verdict,
        "stop_source": stop_source,
        "reason_code": reason_code,
        "feedback_ids": reviewer_feedback_ids,
        "failed_check_ids": failed_check_ids,
        "emitted_check_ids": emitted_check_ids,
    }
    if "spec_repair_findings" in review:
        findings = normalize_spec_repair_findings(
            review.get("spec_repair_findings"), spec_repair_projection
        )
        if (
            stage != "spec"
            or reviewer_verdict != "BLOCK"
            or checks_verdict != "PASS"
            or stop_source != "reviewer_only"
            or reason_code != "requirement_mismatch"
            or not findings
            or findings != review.get("spec_repair_findings")
        ):
            raise StateError("Specification repair findings are inconsistent with the review")
        result["spec_repair_findings"] = findings
    if _REQUIREMENT_REPAIR_HISTORY_FIELD in review:
        requirement_repair = normalize_requirement_repair(
            review.get(_REQUIREMENT_REPAIR_HISTORY_FIELD)
        )
        if (
            stage != "requirements"
            or reviewer_verdict != "BLOCK"
            or checks_verdict != "PASS"
            or stop_source != "reviewer_only"
            or reason_code != "requirement_mismatch"
            or failed_check_ids
        ):
            raise StateError("Requirement repair findings are inconsistent with the review")
        result[_REQUIREMENT_REPAIR_HISTORY_FIELD] = requirement_repair
    extended = _REVIEW_HISTORY_EXTENDED_FIELDS.intersection(review)
    if extended:
        if extended != _REVIEW_HISTORY_EXTENDED_FIELDS:
            raise StateError("Review feedback evidence metadata is incomplete")
        registry = _feedback_registry_record(review["feedback_registry"], "review")
        feedback_status = review["feedback_status"]
        if feedback_status not in {"identified", "unidentified", "not_applicable"}:
            raise StateError("Review feedback evidence status is invalid")
        combined_feedback = (
            failed_check_ids if reviewer_verdict == "PASS" else reviewer_feedback_ids
        )
        registry_ids = {item["id"] for item in registry}
        expected_status = (
            "not_applicable"
            if stop_source == "none"
            else (
                "identified"
                if combined_feedback and all(item in registry_ids for item in combined_feedback)
                else "unidentified"
            )
        )
        if feedback_status != expected_status:
            raise StateError("Review feedback evidence is not in the approved registry")
        result.update(
            {
                "feedback_status": feedback_status,
                "feedback_registry": registry,
            }
        )
    if has_graph_recheck:
        result["graph_recheck"] = _graph_recheck_audit_record(
            review["graph_recheck"], review
        )
    return result


def _learned_prefetch_audit(review: dict[str, Any]) -> dict[str, Any] | None:
    has_audit = "learned_prefetch_audit" in review
    audit = review.get("learned_prefetch_audit")
    evidence = review.get("evidence")
    markers = [
        item for item in evidence if isinstance(item, str) and item.startswith(_PREFETCH_AUDIT_PREFIX)
    ] if isinstance(evidence, list) else []
    if not has_audit and not markers:
        return None
    required = {
        "schema_version",
        "catalog_version",
        "policy_sha256",
        "run_id",
        "attempt",
        "pinned_revision",
        "original_evidence",
        "current_evidence",
        "omitted_metadata_evidence",
    }
    if not isinstance(audit, dict) or set(audit) != required or len(markers) != 1:
        raise StateError("Learned prefetch audit is incomplete")
    if (
        type(audit.get("schema_version")) is not int
        or audit["schema_version"] != 1
        or type(audit.get("catalog_version")) is not int
        or audit["catalog_version"] != 1
        or not isinstance(audit.get("policy_sha256"), str)
        or not _SHA256_RE.fullmatch(audit["policy_sha256"])
        or not isinstance(audit.get("run_id"), str)
        or not _RUN_ID_RE.fullmatch(audit["run_id"])
        or type(audit.get("attempt")) is not int
        or audit["attempt"] < 1
        or not isinstance(audit.get("pinned_revision"), str)
        or not _REVISION_RE.fullmatch(audit["pinned_revision"])
    ):
        raise StateError("Learned prefetch audit identity is invalid")
    from . import sources

    def validate_evidence(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict) or set(value) != {"id", "path", "blob", "size"}:
            raise StateError("Learned prefetch source evidence is invalid")
        if (
            not isinstance(value.get("id"), str)
            or not _EVIDENCE_ID_RE.fullmatch(value["id"])
            or not isinstance(value.get("path"), str)
            or not sources._safe_relative_path(value["path"])
            or sources._is_sensitive_path(value["path"])
            or not isinstance(value.get("blob"), str)
            or not _REVISION_RE.fullmatch(value["blob"])
            or type(value.get("size")) is not int
            or value["size"] < 0
            or value["size"] > sources.MAX_BLOB_BYTES
        ):
            raise StateError("Learned prefetch source evidence metadata is invalid")
        return value

    original = validate_evidence(audit.get("original_evidence"))
    current = validate_evidence(audit.get("current_evidence"))
    if original != current:
        raise StateError("Learned prefetch source changed during application")
    omitted = audit.get("omitted_metadata_evidence")
    if not isinstance(omitted, list) or len(omitted) > 8:
        raise StateError("Learned prefetch omission metadata is invalid")
    normalized = [validate_evidence(item) for item in omitted]
    if (
        normalized != sorted(normalized, key=lambda row: (row["id"], row["path"]))
        or len({item["id"] for item in normalized}) != len(normalized)
        or any(item["id"] == original["id"] for item in normalized)
    ):
        raise StateError("Learned prefetch omission metadata is not normalized")
    encoded = markers[0][len(_PREFETCH_AUDIT_PREFIX) :]
    if len(encoded.encode("utf-8", "strict")) > 4_096:
        raise StateError("Learned prefetch audit exceeds its size limit")
    try:
        persisted = json.loads(encoded)
    except json.JSONDecodeError as exc:
        raise StateError("Learned prefetch audit marker is malformed") from exc
    if persisted != audit or _json_text(audit, sort_keys=True) != encoded:
        raise StateError("Learned prefetch audit marker does not match review metadata")
    return audit


def _validate_review_history(entry: dict[str, Any], stage: str) -> bool:
    present = _REVIEW_HISTORY_FIELDS.intersection(entry)
    if not present:
        if _REQUIREMENT_REPAIR_HISTORY_FIELD in entry:
            raise StateError(f"Review attempt metadata is incomplete for stage {stage}")
        return False
    if present != _REVIEW_HISTORY_FIELDS:
        raise StateError(f"Invalid review attempt metadata for stage {stage}")
    reviewer_verdict = entry.get("reviewer_verdict")
    checks_verdict = entry.get("checks_verdict")
    if (
        not isinstance(reviewer_verdict, str)
        or reviewer_verdict not in {"PASS", "BLOCK"}
        or not isinstance(checks_verdict, str)
        or checks_verdict not in {"PASS", "BLOCK"}
    ):
        raise StateError(f"Invalid review attempt verdicts for stage {stage}")
    stop_source = entry.get("stop_source")
    if stop_source != _expected_stop_source(reviewer_verdict, checks_verdict):
        raise StateError(f"Invalid review attempt stop source for stage {stage}")
    reason_code = entry.get("reason_code")
    if not isinstance(reason_code, str) or reason_code not in _REVIEW_HISTORY_REASON_CODES or (
        stop_source == "none"
    ) != (reason_code == "none"):
        raise StateError(f"Invalid review attempt reason for stage {stage}")
    feedback_ids = _bounded_review_ids(entry.get("feedback_ids"), f"review feedback IDs for {stage}")
    failed_ids = _bounded_check_ids(
        entry.get("failed_check_ids"), f"failed check IDs for {stage}"
    )
    if reviewer_verdict == "PASS" and feedback_ids:
        raise StateError(f"Passing reviewer has feedback IDs for stage {stage}")
    if (checks_verdict == "BLOCK") != bool(failed_ids):
        raise StateError(f"Review attempt failed checks are inconsistent for stage {stage}")
    emitted_ids = entry.get("emitted_check_ids")
    if (
        not isinstance(emitted_ids, list)
        or len(emitted_ids) > MAX_REVIEW_CHECK_IDS
        or any(
            not isinstance(item, str) or not _REVIEW_CHECK_ID_RE.fullmatch(item)
            for item in emitted_ids
        )
        or len(set(emitted_ids)) != len(emitted_ids)
        or any(item not in emitted_ids for item in failed_ids)
    ):
        raise StateError(f"Invalid emitted check IDs for stage {stage}")
    if (entry.get("status") == "passed") != (stop_source == "none"):
        raise StateError(f"Review attempt status is inconsistent for stage {stage}")
    if _REQUIREMENT_REPAIR_HISTORY_FIELD in entry:
        repair_context = requirement_repair_context(entry)
        if (
            stage != "requirements"
            or entry.get("status") != "blocked"
            or repair_context is None
        ):
            raise StateError(
                f"Requirement repair evidence is inconsistent for stage {stage}"
            )
    extended = _REVIEW_HISTORY_EXTENDED_FIELDS.intersection(entry)
    if extended:
        if extended != _REVIEW_HISTORY_EXTENDED_FIELDS:
            raise StateError(f"Review feedback evidence metadata is incomplete for stage {stage}")
        registry = _feedback_registry_record(entry["feedback_registry"], stage)
        combined_feedback = failed_ids if reviewer_verdict == "PASS" else feedback_ids
        registry_ids = {item["id"] for item in registry}
        expected_status = (
            "not_applicable"
            if stop_source == "none"
            else (
                "identified"
                if combined_feedback and all(item in registry_ids for item in combined_feedback)
                else "unidentified"
            )
        )
        if entry.get("feedback_status") != expected_status:
            raise StateError(f"Review feedback evidence is not in the registry for stage {stage}")
    return True


def _graph_recheck_pending_record(
    value: Any,
    *,
    run_id: str,
    attempt: int,
    candidate_digest: Any,
) -> dict[str, Any]:
    """Validate the bounded durable identity of an outstanding graph recheck."""
    if not isinstance(value, dict) or set(value) != _GRAPH_RECHECK_PENDING_FIELDS:
        raise StateError("Graph recheck checkpoint schema is invalid")
    checkpoint_run_id = value.get("run_id")
    if (
        not isinstance(checkpoint_run_id, str)
        or not _RUN_ID_RE.fullmatch(checkpoint_run_id)
        or checkpoint_run_id != run_id
        or value.get("stage") != "graph"
        or type(value.get("attempt")) is not int
        or value["attempt"] < 1
        or value["attempt"] > MAX_STAGE_ATTEMPTS
        or value["attempt"] != attempt
        or not isinstance(value.get("artifact_sha256"), str)
        or not _SHA256_RE.fullmatch(value["artifact_sha256"])
        or not isinstance(candidate_digest, str)
        or not _SHA256_RE.fullmatch(candidate_digest)
        or value["artifact_sha256"] != candidate_digest
        or not isinstance(value.get("registry_sha256"), str)
        or not _SHA256_RE.fullmatch(value["registry_sha256"])
    ):
        raise StateError("Graph recheck checkpoint identity is inconsistent")
    identifiers = _bounded_review_ids(value.get("ids"), "graph recheck IDs")
    if len(set(identifiers)) != len(identifiers):
        raise StateError("Graph recheck IDs must be unique")
    excluded = value.get("excluded_session_sha256")
    if (
        not isinstance(excluded, list)
        or len(excluded) > MAX_STAGE_ATTEMPTS + 1
        or any(not isinstance(item, str) or not _SHA256_RE.fullmatch(item) for item in excluded)
        or len(set(excluded)) != len(excluded)
        or not excluded
    ):
        raise StateError("Graph recheck excluded reviewer identities are invalid")
    return {
        "run_id": checkpoint_run_id,
        "stage": "graph",
        "attempt": attempt,
        "artifact_sha256": value["artifact_sha256"],
        "registry_sha256": value["registry_sha256"],
        "ids": identifiers,
        "excluded_session_sha256": list(excluded),
    }


def _graph_recheck_audit_record(value: Any, review: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate a hash-only summary of the independent graph recheck."""
    if not isinstance(value, dict) or set(value) != _GRAPH_RECHECK_AUDIT_FIELDS:
        raise StateError("Graph recheck audit schema is invalid")
    identifiers = _bounded_review_ids(value.get("ids"), "graph recheck audit IDs")
    if len(set(identifiers)) != len(identifiers):
        raise StateError("Graph recheck audit IDs must be unique")
    dispositions = value.get("dispositions")
    if not isinstance(dispositions, list) or len(dispositions) != len(identifiers):
        raise StateError("Graph recheck dispositions do not match the checkpoint IDs")
    normalized_dispositions: list[dict[str, str]] = []
    for identifier, item in zip(identifiers, dispositions):
        if (
            not isinstance(item, dict)
            or set(item) != {"id", "disposition", "evidence_sha256"}
            or item.get("id") != identifier
            or not isinstance(item.get("disposition"), str)
            or item["disposition"] not in _GRAPH_RECHECK_DISPOSITIONS
            or not isinstance(item.get("evidence_sha256"), str)
            or not _SHA256_RE.fullmatch(item["evidence_sha256"])
        ):
            raise StateError("Graph recheck disposition is invalid")
        normalized_dispositions.append(
            {
                "id": identifier,
                "disposition": item["disposition"],
                "evidence_sha256": item["evidence_sha256"],
            }
        )
    excluded = value.get("excluded_session_sha256")
    if (
        not isinstance(excluded, list)
        or len(excluded) > MAX_STAGE_ATTEMPTS + 1
        or any(not isinstance(item, str) or not _SHA256_RE.fullmatch(item) for item in excluded)
        or len(set(excluded)) != len(excluded)
        or not excluded
    ):
        raise StateError("Graph recheck audit exclusions are invalid")
    reviewer_session = value.get("reviewer_session_sha256")
    reviewer_evidence = value.get("reviewer_evidence_sha256")
    if (
        not isinstance(reviewer_session, str)
        or not _SHA256_RE.fullmatch(reviewer_session)
        or reviewer_session in excluded
        or not isinstance(reviewer_evidence, str)
        or not _SHA256_RE.fullmatch(reviewer_evidence)
    ):
        raise StateError("Graph recheck final reviewer identity is invalid")
    result = {
        "ids": identifiers,
        "dispositions": normalized_dispositions,
        "excluded_session_sha256": list(excluded),
        "reviewer_session_sha256": reviewer_session,
        "reviewer_evidence_sha256": reviewer_evidence,
    }
    if review is not None:
        session_id = review.get("session_id")
        evidence = review.get("evidence")
        evidence_markers = (
            [
                item.partition(":")[2]
                for item in evidence
                if isinstance(item, str) and item.startswith("reviewer_evidence_sha256:")
            ]
            if isinstance(evidence, list)
            else []
        )
        if (
            not isinstance(session_id, str)
            or hashlib.sha256(session_id.encode("utf-8", "strict")).hexdigest()
            != reviewer_session
            or evidence_markers != [reviewer_evidence]
        ):
            raise StateError("Graph recheck audit does not match its final review")
        registry = _feedback_registry_record(review.get("feedback_registry"), "graph")
        registry_ids = {item["id"] for item in registry}
        if any(identifier not in registry_ids for identifier in identifiers):
            raise StateError("Graph recheck audit refers to IDs outside the feedback registry")
        verdict = review.get("verdict")
        reviewer_feedback_ids = review.get("reviewer_feedback_ids", [])
        if (
            verdict not in {"PASS", "BLOCK"}
            or not isinstance(reviewer_feedback_ids, list)
        ):
            raise StateError("Graph recheck final verdict metadata is invalid")
        for item in normalized_dispositions:
            disposition = item["disposition"]
            is_retained = item["id"] in reviewer_feedback_ids
            if disposition in {"confirmed", "unresolved"} and (
                verdict != "BLOCK" or not is_retained
            ):
                raise StateError("Confirmed or unresolved graph recheck finding is not retained")
            if disposition == "cleared" and is_retained:
                raise StateError("Cleared graph recheck finding remains in reviewer feedback")
            if verdict == "PASS" and disposition != "cleared":
                raise StateError("Passing graph recheck must clear every checkpoint ID")
    return result


def _graph_recheck_history_pending(state: dict[str, Any]) -> dict[str, Any] | None:
    """Validate graph recheck lineage and return its latest unresolved checkpoint."""
    graph = state.get("stages", {}).get("graph")
    history = graph.get("history") if isinstance(graph, dict) else None
    if not isinstance(history, list):
        return None
    pending: dict[str, Any] | None = None
    run_id = state.get("run_id")
    for entry in history:
        if not isinstance(entry, dict):
            raise StateError("Graph recheck history entry is invalid")
        status = entry.get("status")
        checkpoint_value = entry.get("graph_recheck_pending")
        audit_value = entry.get("graph_recheck")
        checkpoint: dict[str, Any] | None = None
        if checkpoint_value is not None:
            candidate_digest = (
                entry.get("artifact_sha256")
                if status in {"passed", "blocked"}
                else entry.get("candidate_artifact_sha256")
            )
            checkpoint = _graph_recheck_pending_record(
                checkpoint_value,
                run_id=run_id,
                attempt=entry.get("attempt"),
                candidate_digest=candidate_digest,
            )
            if status in {"passed", "blocked"} and audit_value is None:
                raise StateError("Terminal graph checkpoint is missing its resolution audit")
            if status not in {"running", "failed", "interrupted", "passed", "blocked"}:
                raise StateError("Graph checkpoint is attached to an unsupported attempt")
            if pending is not None:
                if (
                    checkpoint["run_id"] != pending["run_id"]
                    or checkpoint["stage"] != pending["stage"]
                    or checkpoint["artifact_sha256"] != pending["artifact_sha256"]
                    or checkpoint["registry_sha256"] != pending["registry_sha256"]
                    or checkpoint["ids"] != pending["ids"]
                    or checkpoint["attempt"] <= pending["attempt"]
                    or checkpoint["excluded_session_sha256"][: len(pending["excluded_session_sha256"])]
                    != pending["excluded_session_sha256"]
                    or len(checkpoint["excluded_session_sha256"])
                    > len(pending["excluded_session_sha256"]) + 1
                ):
                    raise StateError("Graph recheck checkpoint changed its bound identity")
            pending = checkpoint
        elif status in {"passed", "blocked"} and pending is not None:
            raise StateError("Graph review completed without resolving its pending recheck")

        if audit_value is not None:
            if status not in {"passed", "blocked"} or checkpoint is None:
                raise StateError("Graph recheck audit is not bound to a terminal checkpoint")
            audit = _graph_recheck_audit_record(audit_value)
            if (
                audit["ids"] != checkpoint["ids"]
                or audit["excluded_session_sha256"]
                != checkpoint["excluded_session_sha256"]
            ):
                raise StateError("Graph recheck audit differs from its checkpoint")
            pending = None
    return _copy_json(pending) if pending is not None else None


def _revision(value: Any) -> str:
    if not isinstance(value, str) or not _REVISION_RE.fullmatch(value):
        raise StateError("revision must be a lowercase 40- or 64-character Git object ID")
    return value


def _issue_record(value: Any) -> dict[str, Any]:
    """Validate and normalize the stable JSON identity of a source issue."""
    if not isinstance(value, dict):
        raise StateError("issue must be a JSON object")
    issue = _copy_json(value)
    number = issue.get("number")
    if (
        isinstance(number, bool)
        or not isinstance(number, int)
        or number < 1
        or number > 2_147_483_647
    ):
        raise StateError("issue.number must be a positive 32-bit integer")
    raw_url = _nonempty_text(issue.get("url"), "issue.url")
    if raw_url != raw_url.strip():
        raise StateError("issue.url must not contain surrounding whitespace")
    match = _GITHUB_ISSUE_URL_RE.fullmatch(raw_url)
    if match is None or match.group("number") != str(number):
        raise StateError("issue.url must be the canonical GitHub issue URL for issue.number")
    return issue


def _recovery_record(value: Any) -> dict[str, Any]:
    """Validate the immutable, bounded provenance saved on a derived run."""
    fields = {
        "from_run",
        "classification",
        "reason_code",
        "candidate_commit",
        "verify_artifact_sha256",
        "verify_review_sha256",
        "snapshot_digest",
        "recipe_digest",
        "image_id",
    }
    if not isinstance(value, dict) or set(value) != fields:
        raise StateError("Recovery provenance schema is invalid")
    result = _copy_json(value)
    if not isinstance(result["from_run"], str) or not _RUN_ID_RE.fullmatch(result["from_run"]):
        raise StateError("Recovery source run ID is invalid")
    classification = result["classification"]
    if (
        not isinstance(classification, str)
        or classification not in _RECOVERY_REASONS
        or result["reason_code"] != _RECOVERY_REASONS[classification]
    ):
        raise StateError("Recovery classification or reason code is invalid")
    if not isinstance(result["candidate_commit"], str) or not _REVISION_RE.fullmatch(
        result["candidate_commit"]
    ):
        raise StateError("Recovery candidate commit is invalid")
    for key in (
        "verify_artifact_sha256",
        "verify_review_sha256",
        "snapshot_digest",
        "recipe_digest",
    ):
        if not isinstance(result[key], str) or not _SHA256_RE.fullmatch(result[key]):
            raise StateError(f"Recovery {key} is invalid")
    if not isinstance(result["image_id"], str) or not _IMAGE_ID_RE.fullmatch(
        result["image_id"]
    ):
        raise StateError("Recovery image identity is invalid")
    return result


class Store:
    """Persist per-run state in SQLite with process-safe stage locking."""

    def __init__(self, state_dir: Path):
        if not isinstance(state_dir, Path) or not state_dir.is_absolute():
            raise StateError("state_dir must be an absolute pathlib.Path")
        self.state_dir = state_dir
        self.runs_dir = state_dir / "runs"
        self._renewal_failures: dict[str, int] = {}

    def create(
        self,
        revision: str,
        *,
        self_host: dict[str, Any] | None = None,
        recovery: dict[str, Any] | None = None,
        codekb_reference: dict[str, str] | None = None,
        workspace: bool = False,
        review_advisories: bool = False,
    ) -> str:
        """Create a run pinned to a nonempty source revision and return its ID."""
        revision = _revision(revision)
        provenance = None if recovery is None else _recovery_record(recovery)
        scope = None
        if self_host is not None:
            try:
                scope = _self_host.validate_record(self_host)
            except _self_host.SelfHostError as exc:
                raise StateError(str(exc)) from exc
            if scope["base_revision"] != revision:
                raise StateError("Self-host scope base does not match the run revision")
        if workspace and scope is not None:
            raise StateError("A self-host run cannot add files beyond its grant")
        if review_advisories and scope is not None:
            raise StateError("A self-host run cannot use review advisories")
        storage.ensure_private(self.state_dir)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        for _ in range(8):
            run_id = uuid.uuid4().hex
            run_dir = self._path_for(run_id)
            try:
                run_dir.mkdir(mode=0o700)
            except FileExistsError:
                continue
            run_dir.chmod(0o700)
            state = {
                "schema_version": _SELF_HOST_SCHEMA_VERSION if scope is not None else _SCHEMA_VERSION,
                "run_id": run_id,
                "revision": revision,
                "issue": None,
                "issue_sha256": None,
                "stages": {
                    stage: {"status": "pending", "attempts": 0, "history": []}
                    for stage in STAGES
                },
                "checks": {},
                "reviews": {},
                "evidence": [],
                "approval_requirements": [],
                "operator_approvals": {},
                "risk_approvals": {},
            }
            if scope is not None:
                state["self_host_scope"] = scope
            if provenance is not None:
                state["recovery"] = provenance
            if codekb_reference is not None:
                state["codekb_reference"] = codekb_reference
            if workspace:
                state["workspace"] = {"version": _WORKSPACE_RECORD_VERSION}
            if review_advisories:
                state["review_advisories"] = {"version": _REVIEW_ADVISORIES_RECORD_VERSION}
            db_path = run_dir / _DB_NAME
            try:
                with closing(
                    sqlite3.connect(db_path, timeout=_BUSY_TIMEOUT_MS / 1_000)
                ) as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
                    db.execute(
                        "CREATE TABLE state (id INTEGER PRIMARY KEY CHECK (id = 1), payload TEXT NOT NULL)"
                    )
                    db.execute(
                        f"CREATE TABLE {_REQUIREMENT_EVIDENCE_TABLE} ("
                        "attempt INTEGER PRIMARY KEY, payload TEXT NOT NULL)"
                    )
                    interventions.create_table(db, from_run_start=True)
                    db.execute(
                        "INSERT INTO state (id, payload) VALUES (1, ?)",
                        (_json_text(state, sort_keys=False),),
                    )
                    db.commit()
                return run_id
            except Exception:
                # A failed initialization cannot be used as a valid run.
                try:
                    db_path.unlink(missing_ok=True)
                    run_dir.rmdir()
                except OSError:
                    pass
                raise
        raise StateError("Unable to allocate a unique run ID")

    def record_snapshot_preflight(
        self, run_id: str, capacity: dict[str, int] | None, *, self_host: dict[str, Any] | None = None
    ) -> None:
        """Record or clear a run-level preflight refusal without consuming an attempt."""
        if capacity is not None and snapshot_capacity_record(capacity) is None:
            raise StateError("Snapshot capacity evidence is invalid")
        with self.hold_stage_admission(run_id):
            with closing(self._connect(run_id)) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    state = self._read_state(db, run_id)
                    self._validate_state(state, run_id)
                    self._check_self_host_scope(state, self_host)
                    if capacity is None:
                        state.pop("snapshot_preflight", None)
                    else:
                        state["snapshot_preflight"] = {
                            "failure_class": "snapshot_capacity_exceeded",
                            "snapshot_capacity": snapshot_capacity_record(capacity),
                        }
                    self._write_state(db, state)
                    db.commit()
                except Exception:
                    db.rollback()
                    raise

    def load(self, run_id: str) -> dict[str, Any]:
        """Load and validate a run snapshot, including saved stage digests."""
        with closing(self._connect(run_id, read_only=True)) as db:
            state = self._read_state(db, run_id)
        self._validate_state(state, run_id)
        return state

    def load_status(self, run_id: str) -> dict[str, Any]:
        """Load history for status display, allowing only old mixed-scope records."""
        with closing(self._connect(run_id, read_only=True)) as db:
            state = self._read_state(db, run_id)
        self._validate_state(state, run_id, allow_legacy_status_scope=True)
        return state

    @staticmethod
    def requirements_started_at(state: dict[str, Any], digest: str) -> int | None:
        """Return when the passed requirements attempt with this artifact started."""
        times = [entry.get("started_at_ms") for entry in state["stages"]["requirements"]["history"]
                 if entry.get("status") == "passed" and entry.get("artifact_sha256") == digest]
        # Attempts of older versions may lack the time, so their order is unknown.
        return max((value for value in times if value is not None), default=None)

    def find_requirements_started_at(self, digest: str) -> int | None:
        """Look for that attempt in every local run. Unreadable runs do not count."""
        times = []
        try:
            names = sorted(path.name for path in self.runs_dir.iterdir())
        except OSError:
            return None
        for name in names:
            try:
                times.append(self.requirements_started_at(self.load(name), digest))
            except (StateError, OSError, sqlite3.Error):
                continue
        return max((value for value in times if value is not None), default=None)

    @staticmethod
    def pending_graph_recheck(state: dict[str, Any]) -> dict[str, Any] | None:
        """Return the latest durable graph recheck checkpoint, if one is outstanding."""
        if not isinstance(state, dict) or not isinstance(state.get("run_id"), str):
            raise StateError("Graph recheck state is invalid")
        context = _GRAPH_RECHECK_CONTEXT.get()
        if context is not None and context.get("stage") == "graph":
            if context.get("run_id") != state.get("run_id"):
                raise StateError("Graph recheck cannot cross run boundaries")
        return _graph_recheck_history_pending(state)

    def checkpoint_graph_recheck(self, pending: dict[str, Any]) -> None:
        """Persist or extend a pending graph recheck under the active stage lease."""
        context = _GRAPH_RECHECK_CONTEXT.get()
        if (
            not isinstance(context, dict)
            or context.get("store") is not self
            or context.get("stage") != "graph"
            or not isinstance(context.get("run_id"), str)
            or not isinstance(context.get("token"), str)
            or type(context.get("attempt")) is not int
            or not isinstance(context.get("callback_state"), dict)
        ):
            raise StateError("Graph recheck checkpoint requires the active graph review context")
        run_id = context["run_id"]
        attempt = context["attempt"]
        callback_state = context["callback_state"]
        callback_pending = _graph_recheck_history_pending(callback_state)
        with closing(self._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                state = self._read_state(db, run_id)
                self._validate_state(state, run_id)
                _record, entry, _lease = self._owned_attempt(
                    state, "graph", context["token"]
                )
                if entry.get("attempt") != attempt:
                    raise StateError("Graph recheck attempt binding changed")
                candidate_digest = entry.get("candidate_artifact_sha256")
                normalized = _graph_recheck_pending_record(
                    pending,
                    run_id=run_id,
                    attempt=attempt,
                    candidate_digest=candidate_digest,
                )
                existing = entry.get("graph_recheck_pending")
                existing_normalized = (
                    _graph_recheck_pending_record(
                        existing,
                        run_id=run_id,
                        attempt=attempt,
                        candidate_digest=candidate_digest,
                    )
                    if existing is not None
                    else None
                )
                base = existing_normalized or callback_pending
                if base is not None:
                    if (
                        normalized["run_id"] != base["run_id"]
                        or normalized["stage"] != base["stage"]
                        or normalized["artifact_sha256"] != base["artifact_sha256"]
                        or normalized["registry_sha256"] != base["registry_sha256"]
                        or normalized["ids"] != base["ids"]
                        or normalized["attempt"] < base["attempt"]
                        or normalized["excluded_session_sha256"][
                            : len(base["excluded_session_sha256"])
                        ]
                        != base["excluded_session_sha256"]
                        or len(normalized["excluded_session_sha256"])
                        > len(base["excluded_session_sha256"]) + 1
                    ):
                        raise StateError("Graph recheck retry changed its bound identity")
                elif _graph_recheck_history_pending(state) is not None:
                    raise StateError("Graph recheck checkpoint omitted an earlier pending identity")
                entry["graph_recheck_pending"] = normalized
                self._write_state(db, state)
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise

    def bind_issue(
        self,
        run_id: str,
        issue: dict[str, Any],
        *,
        self_host: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Bind an issue once, before the requirements stage is entered."""
        issue = _issue_record(issue)
        with closing(self._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                state = self._read_state(db, run_id)
                self._validate_state(state, run_id)
                scope = self._check_self_host_scope(state, self_host)
                if scope is not None:
                    try:
                        actual_issue_ref = _self_host.issue_reference(issue)
                        actual_issue_sha256 = _self_host.issue_digest(
                            issue, state["revision"]
                        )
                    except _self_host.SelfHostError as exc:
                        raise StateError(str(exc)) from exc
                    if (
                        actual_issue_ref != scope["issue"]
                        or actual_issue_sha256 != scope["issue_sha256"]
                    ):
                        raise StateError("Issue content does not match the self-host grant")
                if state["issue"] is not None:
                    if state["issue"] != issue:
                        raise StateError("Issue binding is immutable")
                    db.commit()
                    return state
                state["issue"] = issue
                state["issue_sha256"] = _digest(issue)
                self._write_state(db, state)
                db.commit()
                return state
            except Exception:
                db.rollback()
                raise

    def run_dir(self, run_id: str) -> Path:
        """Return the existing, path-checked directory for reports or a worktree."""
        run_dir = self._path_for(run_id)
        if run_dir.is_symlink() or not run_dir.is_dir():
            raise StateError("Unknown run ID")
        if not (run_dir / _DB_NAME).is_file() or (run_dir / _DB_NAME).is_symlink():
            raise StateError("Unknown run ID")
        return run_dir

    def hold_stage_admission(self, run_id: str) -> Any:
        """Return a context in which no stage of this run can start.

        ``run_stage`` admits a stage under the same lock and refuses a run
        without a directory, so such a run needs no lock.
        """
        try:
            run_dir = self.run_dir(run_id)
        except StateError:
            return nullcontext()
        return _RunFileLock(run_dir / "stage.lock")

    def get_artifact(self, run_id: str, stage: str) -> dict[str, Any]:
        """Return an artifact only after its review and prerequisite chain validate."""
        if stage not in STAGES:
            raise StateError(f"Unknown stage: {stage!r}")
        state = self.load(run_id)
        self._verify_passed_stage(state, stage)
        return _copy_json(state["stages"][stage]["artifact"])

    def requirement_repair_context(
        self, run_id: str, entry: Any
    ) -> dict[str, Any] | None:
        """Return safe findings, marking candidate text available only after DB verification."""
        context = requirement_repair_context(entry)
        if context is None or not context.get("available"):
            return context
        try:
            self._assert_private_run_storage(run_id)
            with closing(self._connect(run_id, read_only=True)) as db:
                db.execute("BEGIN")
                state = self._read_state(db, run_id)
                self._validate_state(state, run_id)
                history = state.get("stages", {}).get("requirements", {}).get("history", [])
                attempt = context["attempt"]
                if (
                    attempt > len(history)
                    or history[attempt - 1] != entry
                    or not self._verified_requirement_evidence(db, state, entry, context)
                ):
                    context["available"] = False
        except (OSError, StateError, sqlite3.Error):
            context["available"] = False
        return context

    def requirement_evidence(
        self,
        run_id: str,
        attempt: int,
        *,
        self_host: dict[str, Any] | None = None,
    ) -> list[dict[str, str]]:
        """Return per-attempt candidate rows only through an explicit local read."""
        if type(attempt) is not int or not 1 <= attempt <= MAX_STAGE_ATTEMPTS:
            raise StateError("Requirement evidence integrity check failed")
        self._assert_private_run_storage(run_id)
        with closing(self._connect(run_id, read_only=True)) as db:
            db.execute("BEGIN")
            state = self._read_state(db, run_id)
            self._validate_state(state, run_id)
            self._check_self_host_scope(state, self_host)
            history = state.get("stages", {}).get("requirements", {}).get("history", [])
            if attempt > len(history):
                raise StateError("Requirement evidence integrity check failed")
            entry = history[attempt - 1]
            context = requirement_repair_context(entry)
            if context is None or not context.get("available"):
                raise StateError("Requirement evidence integrity check failed")
            record = self._read_requirement_evidence_record(db, attempt)
            if record is None or not self._verify_requirement_evidence_record(
                state, entry, context, record
            ):
                raise StateError("Requirement evidence integrity check failed")
            return _copy_json(record["requirements"])

    def _assert_private_run_storage(self, run_id: str) -> None:
        """Require caller-owned run storage inaccessible to other local users."""
        run_dir = self._path_for(run_id)
        database_path = run_dir / _DB_NAME
        try:
            directory_stat = os.lstat(run_dir)
            database_stat = os.lstat(database_path)
            caller_uid = os.getuid()
        except (AttributeError, OSError) as exc:
            raise StateError("Requirement evidence is unavailable in private local storage") from exc
        if (
            not stat.S_ISDIR(directory_stat.st_mode)
            or stat.S_ISLNK(directory_stat.st_mode)
            or directory_stat.st_uid != caller_uid
            or stat.S_IMODE(directory_stat.st_mode) & 0o077
            or not stat.S_ISREG(database_stat.st_mode)
            or stat.S_ISLNK(database_stat.st_mode)
            or database_stat.st_uid != caller_uid
        ):
            raise StateError("Requirement evidence is unavailable in private local storage")

    @staticmethod
    def _ensure_requirement_evidence_table(db: sqlite3.Connection) -> None:
        db.execute(
            f"CREATE TABLE IF NOT EXISTS {_REQUIREMENT_EVIDENCE_TABLE} ("
            "attempt INTEGER PRIMARY KEY, payload TEXT NOT NULL)"
        )
        try:
            columns = [
                row[1]
                for row in db.execute(
                    f"PRAGMA table_info({_REQUIREMENT_EVIDENCE_TABLE})"
                ).fetchall()
            ]
        except sqlite3.Error as exc:
            raise StateError("Requirement evidence integrity check failed") from exc
        if columns != ["attempt", "payload"]:
            raise StateError("Requirement evidence integrity check failed")

    @staticmethod
    def _read_requirement_evidence_record(
        db: sqlite3.Connection, attempt: int
    ) -> dict[str, Any] | None:
        try:
            table = db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
                (_REQUIREMENT_EVIDENCE_TABLE,),
            ).fetchone()
            if table is None:
                return None
            columns = [
                row[1]
                for row in db.execute(
                    f"PRAGMA table_info({_REQUIREMENT_EVIDENCE_TABLE})"
                ).fetchall()
            ]
            if columns != ["attempt", "payload"]:
                raise StateError("Requirement evidence integrity check failed")
            row = db.execute(
                f"SELECT payload FROM {_REQUIREMENT_EVIDENCE_TABLE} WHERE attempt = ?",
                (attempt,),
            ).fetchone()
            if row is None:
                return None
            payload = json.loads(row[0])
        except (sqlite3.Error, json.JSONDecodeError, TypeError) as exc:
            raise StateError("Requirement evidence integrity check failed") from exc
        if not isinstance(payload, dict):
            raise StateError("Requirement evidence integrity check failed")
        return payload

    @staticmethod
    def _verify_requirement_evidence_record(
        state: dict[str, Any],
        entry: dict[str, Any],
        context: dict[str, Any],
        record: dict[str, Any],
    ) -> bool:
        fields = {
            "run_id",
            "revision",
            "issue_sha256",
            "attempt",
            "input_sha256",
            "artifact_sha256",
            "review_sha256",
            "evidence_catalog_sha256",
            "evidence_ids",
            "findings",
            "candidate_rows_sha256",
            "requirements",
            "binding_sha256",
        }
        if not isinstance(record, dict) or set(record) != fields:
            return False
        try:
            repair = normalize_requirement_repair(
                {
                    "input_sha256": record.get("input_sha256"),
                    "evidence_catalog_sha256": record.get("evidence_catalog_sha256"),
                    "evidence_ids": record.get("evidence_ids"),
                    "findings": record.get("findings"),
                }
            )
            requirements = _validated_requirement_candidate_rows(
                record.get("requirements")
            )
            expected = _requirement_binding_record(
                run_id=state["run_id"],
                revision=state["revision"],
                issue_sha256=state["issue_sha256"],
                attempt=entry["attempt"],
                repair=repair,
                artifact_sha256=entry["artifact_sha256"],
                review_sha256=entry["review_sha256"],
                candidate_rows=requirements,
            )
            expected_context = _requirement_repair_history_record(
                entry, expected, available=True
            )
        except (KeyError, StateError, TypeError):
            return False
        return record == expected and context == expected_context

    def _verified_requirement_evidence(
        self,
        db: sqlite3.Connection,
        state: dict[str, Any],
        entry: dict[str, Any],
        context: dict[str, Any],
    ) -> bool:
        try:
            record = self._read_requirement_evidence_record(db, context["attempt"])
        except StateError:
            return False
        return record is not None and self._verify_requirement_evidence_record(
            state, entry, context, record
        )

    @staticmethod
    def _read_implement_rejection(
        db: sqlite3.Connection, state: dict[str, Any], entry: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Return the record of one blocked attempt, or None when it has none."""
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (_IMPLEMENT_REJECTION_TABLE,),
        ).fetchone() is None:
            return None
        row = db.execute(
            f"SELECT payload FROM {_IMPLEMENT_REJECTION_TABLE} WHERE attempt = ?",
            (entry.get("attempt"),),
        ).fetchone()
        if row is None:
            return None
        record = json.loads(row[0])
        if not isinstance(record, dict):
            raise StateError("Saved implement rejection does not match its attempt")
        body = {key: value for key, value in record.items() if key != "record_sha256"}
        bound = {
            "run_id": state.get("run_id"),
            "revision": state.get("revision"),
            "attempt": entry.get("attempt"),
            "artifact_sha256": entry.get("artifact_sha256"),
            "review_sha256": entry.get("review_sha256"),
        }
        if (
            record.get("record_sha256") != _digest(body)
            or any(body.get(key) != value for key, value in bound.items())
            or not isinstance(body.get("findings"), list)
            or not isinstance(body.get("edits"), list)
        ):
            raise StateError("Saved implement rejection does not match its attempt")
        return record

    def implement_test_failure(self, run_id: str, attempt: int) -> dict[str, Any] | None:
        """Return the saved repository test failure of one attempt. Untrusted candidate output.

        This is help for the next worker, not gate evidence, so an unreadable
        record is left out instead of stopping the retry.
        """
        try:
            self._assert_private_run_storage(run_id)
            with closing(self._connect(run_id, read_only=True)) as db:
                row = db.execute(
                    f"SELECT payload FROM {_TEST_FAILURE_TABLE} WHERE attempt = ?", (attempt,)
                ).fetchone()
            value = json.loads(row[0]) if row is not None else None
        except (OSError, StateError, sqlite3.Error, TypeError, ValueError, RecursionError):
            return None
        return value if isinstance(value, dict) else None

    def test_baseline_passed(self, run_id: str, key: str) -> bool:
        with closing(self._connect(run_id, read_only=True)) as db:
            return db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (_TEST_BASELINE_TABLE,)
            ).fetchone() is not None and db.execute(
                f"SELECT 1 FROM {_TEST_BASELINE_TABLE} WHERE key = ?", (key,)
            ).fetchone() is not None

    def save_test_baseline(self, run_id: str, key: str) -> None:
        with closing(self._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(f"CREATE TABLE IF NOT EXISTS {_TEST_BASELINE_TABLE} (key TEXT PRIMARY KEY)")
            db.execute(f"INSERT OR REPLACE INTO {_TEST_BASELINE_TABLE} VALUES (?)", (key,))
            db.commit()

    def save_premise_check(self, run_id: str, stage: str, attempt: int, record: dict[str, Any]) -> None:
        with closing(self._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                f"CREATE TABLE IF NOT EXISTS {_PREMISE_TABLE} (stage TEXT NOT NULL, attempt INTEGER NOT NULL, "
                "payload TEXT NOT NULL, PRIMARY KEY (stage, attempt))")
            # An attempt that paused for a question gives its number to the next one: keep its sessions.
            row = db.execute(
                f"SELECT payload FROM {_PREMISE_TABLE} WHERE stage = ? AND attempt = ?", (stage, attempt)
            ).fetchone()
            if row is not None:
                sessions = [*json.loads(row[0])["session_sha256"], *record["session_sha256"]]
                record = {**record, "session_sha256": list(dict.fromkeys(sessions))}
            db.execute(
                f"INSERT OR REPLACE INTO {_PREMISE_TABLE} VALUES (?, ?, ?)",
                (stage, attempt, _json_text(record, sort_keys=True)))
            db.commit()

    def premise_sessions(self, run_id: str) -> set[str]:
        """Return the digests of every saved premise session. Empty when none can be read."""
        try:
            with closing(self._connect(run_id, read_only=True)) as db:
                rows = db.execute(f"SELECT payload FROM {_PREMISE_TABLE}").fetchall()
            return {item for row in rows for item in json.loads(row[0])["session_sha256"]}
        except (OSError, StateError, sqlite3.Error, KeyError, TypeError, ValueError, RecursionError):
            return set()

    def premise_check(self, run_id: str, stage: str) -> dict[str, Any] | None:
        """Return the latest premise check of a stage. Only for status, so an unreadable one is left out."""
        try:
            with closing(self._connect(run_id, read_only=True)) as db:
                row = db.execute(
                    f"SELECT attempt, payload FROM {_PREMISE_TABLE} WHERE stage = ? ORDER BY attempt DESC",
                    (stage,),
                ).fetchone()
            if row is None:
                return None
            value = json.loads(row[1])
            statement = value["statement"]
            if statement is not None and not isinstance(statement, str):
                return None
            return {"attempt": row[0], "statement": statement, "verified": value["verified"] is True}
        except (OSError, StateError, sqlite3.Error, KeyError, TypeError, ValueError, RecursionError):
            return None

    def implement_rejection(self, run_id: str, attempt: int) -> dict[str, Any] | None:
        """Read what one blocked implement attempt rejected.

        This is help for the next worker, not gate evidence, so a record that is
        missing, changed or unreadable is left out instead of stopping the retry.
        """
        try:
            self._assert_private_run_storage(run_id)
            with closing(self._connect(run_id, read_only=True)) as db:
                db.execute("BEGIN")
                state = self._read_state(db, run_id)
                self._validate_state(state, run_id)
                history = state["stages"]["implement"].get("history", [])
                entry = next(
                    (
                        item for item in history
                        if item.get("attempt") == attempt and item.get("status") == "blocked"
                    ),
                    None,
                )
                if entry is None:
                    return None
                return self._read_implement_rejection(db, state, entry)
        except (OSError, StateError, sqlite3.Error, TypeError, ValueError, RecursionError):
            return None

    @staticmethod
    def _read_review_notes(
        db: sqlite3.Connection, state: dict[str, Any], stage: str, entry: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Return why one attempt was blocked, or None when the run did not keep it."""
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (_REVIEW_NOTES_TABLE,),
        ).fetchone() is None:
            return None
        row = db.execute(
            f"SELECT payload FROM {_REVIEW_NOTES_TABLE} WHERE stage = ? AND attempt = ?",
            (stage, entry.get("attempt")),
        ).fetchone()
        if row is None:
            return None
        record = json.loads(row[0])
        if not isinstance(record, dict):
            raise StateError("Saved review notes do not match their attempt")
        body = {key: value for key, value in record.items() if key != "record_sha256"}
        bound = {
            "run_id": state.get("run_id"),
            "revision": state.get("revision"),
            "stage": stage,
            "attempt": entry.get("attempt"),
            "artifact_sha256": entry.get("artifact_sha256"),
            "review_sha256": entry.get("review_sha256"),
        }
        if (
            record.get("record_sha256") != _digest(body)
            or any(body.get(key) != value for key, value in bound.items())
            or not isinstance(body.get("notes"), list)
            or not isinstance(body.get("findings"), list)
            or not isinstance(body.get("requirements"), list)
        ):
            raise StateError("Saved review notes do not match their attempt")
        return record

    @staticmethod
    def _read_review_advisories(
        db: sqlite3.Connection, state: dict[str, Any], stage: str, entry: dict[str, Any]
    ) -> list[dict[str, str]]:
        """Return the advisories of one reviewed attempt; a run keeps no record of an attempt without any."""
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (_REVIEW_ADVISORIES_TABLE,),
        ).fetchone() is None:
            return []
        row = db.execute(
            f"SELECT payload FROM {_REVIEW_ADVISORIES_TABLE} WHERE stage = ? AND attempt = ?",
            (stage, entry.get("attempt")),
        ).fetchone()
        if row is None:
            return []
        record = json.loads(row[0])
        if not isinstance(record, dict):
            raise StateError("Saved review advisories do not match their attempt")
        body = {key: value for key, value in record.items() if key != "record_sha256"}
        bound = {
            "run_id": state.get("run_id"),
            "revision": state.get("revision"),
            "stage": stage,
            "attempt": entry.get("attempt"),
            "artifact_sha256": entry.get("artifact_sha256"),
            "review_sha256": entry.get("review_sha256"),
        }
        items = body.get("advisories")
        if (
            record.get("record_sha256") != _digest(body)
            or any(body.get(key) != value for key, value in bound.items())
            or not isinstance(items, list)
            or bounded_review_advisories(items, MAX_ATTEMPT_ADVISORIES) != items
        ):
            raise StateError("Saved review advisories do not match their attempt")
        return items

    def review_advisories_report(
        self, run_id: str, *, self_host: dict[str, Any] | None = None
    ) -> list[dict[str, Any]] | None:
        """List the advisories of each attempt for a local read, or None for a run without the option."""
        self._assert_private_run_storage(run_id)
        report: list[dict[str, Any]] = []
        with closing(self._connect(run_id, read_only=True)) as db:
            db.execute("BEGIN")
            state = self._read_state(db, run_id)
            self._validate_state(state, run_id)
            self._check_self_host_scope(state, self_host)
            if "review_advisories" not in state:
                return None
            for stage in ADVISORY_STAGES:
                for entry in state["stages"][stage].get("history", []):
                    if entry.get("status") not in {"blocked", "passed"}:
                        continue
                    item = {"stage": stage, "attempt": entry["attempt"], "status": entry["status"]}
                    try:
                        advisories = self._read_review_advisories(db, state, stage, entry)
                    except (StateError, sqlite3.Error, TypeError, KeyError, ValueError, RecursionError):
                        report.append({**item, "available": False, "advisories": []})
                        continue
                    if advisories:
                        report.append({**item, "available": True, "advisories": advisories})
        return report

    def review_advisory_counts(self, run_id: str) -> dict[str, int | None] | None:
        """Count advisories per stage, without their text. None for a stage that cannot be read."""
        try:
            report = self.review_advisories_report(run_id)
        except (OSError, StateError, sqlite3.Error, TypeError, KeyError, ValueError, RecursionError):
            return {stage: None for stage in ADVISORY_STAGES}
        if report is None:
            return None
        counts: dict[str, int | None] = {stage: 0 for stage in ADVISORY_STAGES}
        for item in report:
            stage = item["stage"]
            if not item["available"]:
                counts[stage] = None
            elif counts[stage] is not None:
                counts[stage] += len(item["advisories"])
        return counts

    def review_note_for_retry(self, run_id: str, stage: str, attempt: int) -> dict[str, Any] | None:
        """Read one blocked attempt's notes as help for the next worker, not as gate evidence."""
        try:
            self._assert_private_run_storage(run_id)
            with closing(self._connect(run_id, read_only=True)) as db:
                db.execute("BEGIN")
                state = self._read_state(db, run_id)
                self._validate_state(state, run_id)
                entry = next(
                    (
                        item for item in state["stages"][stage].get("history", [])
                        if item.get("attempt") == attempt and item.get("status") == "blocked"
                    ),
                    None,
                )
                return None if entry is None else self._read_review_notes(db, state, stage, entry)
        except (OSError, StateError, sqlite3.Error, TypeError, KeyError, ValueError, RecursionError):
            return None

    def review_notes_report(
        self, run_id: str, *, self_host: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Explain every blocked attempt, only for a local read."""
        self._assert_private_run_storage(run_id)
        unreadable = (StateError, sqlite3.Error, TypeError, KeyError, ValueError, RecursionError)
        report: list[dict[str, Any]] = []
        with closing(self._connect(run_id, read_only=True)) as db:
            db.execute("BEGIN")
            state = self._read_state(db, run_id)
            self._validate_state(state, run_id)
            self._check_self_host_scope(state, self_host)
            versions = self._read_attempt_factory(db)
            for stage in STAGES:
                stage_record = state["stages"][stage]
                attempts: list[dict[str, Any]] = []
                for entry in stage_record.get("history", []):
                    if entry.get("status") not in {"blocked", "passed"}:
                        continue
                    item: dict[str, Any] = {
                        "stage": stage,
                        "attempt": entry["attempt"],
                        "status": entry["status"],
                    }
                    attempts.append(item)
                    if entry["status"] == "passed":
                        artifact = stage_record.get("artifact")
                        if stage == "requirements" and stage_record.get("status") == "passed":
                            item["requirements"] = _requirement_candidate_rows(artifact)
                        continue
                    item.update(
                        {
                            key: _copy_json(entry.get(key))
                            for key in ("reason_code", "stop_source", "failed_check_ids", "feedback_ids")
                        }
                    )
                    item["factory_version"], item["factory_source_sha256"] = versions.get(
                        (stage, entry["attempt"], entry.get("started_at_ms")), (UNKNOWN_FACTORY_VERSION,) * 2
                    )
                    item.update({"available": False, "reviewer_notes": [], "findings": []})
                    try:
                        if stage == "implement":
                            record = self._read_implement_rejection(db, state, entry)
                            if record is not None:
                                item["available"] = bool(record["findings"])
                                item["reviewer_notes"] = list(record["findings"])
                                item["candidate_paths"] = [edit["path"] for edit in record["edits"]]
                            continue
                        record = self._read_review_notes(db, state, stage, entry)
                        if stage == "spec":
                            item["findings"] = _copy_json(entry.get("spec_repair_findings") or [])
                        if record is None:
                            continue
                        # A record of a BLOCK whose text was dropped says nothing.
                        item["available"] = bool(record["notes"] or record["findings"])
                        item["reviewer_notes"] = list(record["notes"])
                        if stage == "requirements":
                            texts = {
                                row["requirement_id"]: row["text"] for row in record["requirements"]
                            }
                            item["findings"] = [
                                {**finding, "requirement_text": texts.get(finding.get("requirement_id"))}
                                for finding in record["findings"]
                            ]
                            for key in ("requirements", "requirement_count", "requirement_limit"):
                                item[key] = _copy_json(record[key])
                    except unreadable:
                        item["available"] = False
                for index, item in enumerate(attempts):
                    if item["status"] != "blocked":
                        continue
                    if index + 1 < len(attempts):
                        item["next_reviewed_attempt"] = _review_changes(item, attempts[index + 1])
                    report.append(item)
        return report

    def require_operator_approval(self, run_id: str, stage: str) -> dict[str, Any]:
        """Require an explicit operator action before this passed stage is consumed."""
        if stage not in STAGES:
            raise StateError(f"Unknown stage: {stage!r}")
        with closing(self._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                state = self._read_state(db, run_id)
                self._validate_state(state, run_id)
                requirements = state.setdefault("approval_requirements", [])
                approvals = state.setdefault("operator_approvals", {})
                if stage not in requirements:
                    requirements.append(stage)
                    requirements.sort(key=STAGES.index)
                    # Existing approval data is retained as stale evidence only;
                    # the exact current chain is checked at every use.
                    self._write_state(db, state)
                db.commit()
                return state
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise

    def approve_stage(
        self,
        run_id: str,
        stage: str,
        *,
        rollback_plan: str | None = None,
    ) -> dict[str, Any]:
        """Approve a current optional gate and, when required, change-risk gate."""
        if stage not in STAGES:
            raise StateError(f"Unknown stage: {stage!r}")
        with closing(self._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                state = self._read_state(db, run_id)
                self._validate_state(state, run_id)
                risk_status = self.risk_approval_status(state)
                risk_gate_active = risk_status not in {"not_required", "not_ready"}
                risk_required = risk_status in {
                    "not_assessed", "invalid", "review_required", "pending", "stale"
                }
                if risk_required and stage != "implement":
                    raise StateError("Change-risk approval is bound to the implement stage")
                if risk_status == "review_required":
                    raise StateError(
                        "Two independent passing change-risk reviews are required before approval"
                    )
                if rollback_plan is not None and risk_status not in {"pending", "stale"}:
                    raise StateError("A rollback plan is accepted only for a required change-risk approval")
                if (
                    stage not in state.get("approval_requirements", [])
                    and not (stage == "implement" and risk_gate_active)
                ):
                    raise StateError("Operator approval is not required for this stage")
                if risk_gate_active and risk_status != "approved" and stage != "implement":
                    raise StateError("Change-risk approval is bound to the implement stage")
                for prior_stage in STAGES[: STAGES.index(stage)]:
                    self._verify_passed_stage(state, prior_stage)
                self._verify_passed_stage(state, stage, enforce_approval=False)
                record = state["stages"][stage]
                newly_approved = ["change_risk"] if risk_status in {"pending", "stale"} else []
                if self.operator_approval_status(state, stage) in {"pending", "stale"}:
                    newly_approved.append("operator")
                if risk_status in {"pending", "stale"}:
                    plan_digest = _rollback_plan_digest(rollback_plan)
                    assessment = self.change_risk_assessment(state)
                    if assessment.get("status") != "valid" or assessment.get("band") not in {
                        "high", "unknown"
                    }:
                        raise StateError("A validated high or unknown change-risk report is required")
                    if not self._change_risk_reviews_valid(
                        state.get("reviews", {}).get("implement"),
                        state.get("stages", {}).get("implement", {}).get("artifact"),
                    ):
                        raise StateError("Two independent passing change-risk reviews are required")
                    state.setdefault("risk_approvals", {})["implement"] = {
                        "stage": "implement",
                        "artifact_sha256": record["artifact_sha256"],
                        "review_sha256": record["review_sha256"],
                        "prerequisites": dict(record["prerequisites"]),
                        "change_risk_sha256": assessment["sha256"],
                        "rollback_plan_sha256": plan_digest,
                        "approved_at_ms": int(time.time() * 1_000),
                    }
                elif risk_required:
                    raise StateError(f"Change-risk approval is not current ({risk_status})")
                if stage in state.get("approval_requirements", []):
                    approval = {
                        "stage": stage,
                        "artifact_sha256": record["artifact_sha256"],
                        "review_sha256": record["review_sha256"],
                        "prerequisites": dict(record["prerequisites"]),
                        "approved_at_ms": int(time.time() * 1_000),
                    }
                    state.setdefault("operator_approvals", {})[stage] = approval
                self._write_state(db, state)
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
        if newly_approved:
            interventions.note(
                self, state, "stage_approval",
                {
                    "artifact_sha256": record["artifact_sha256"],
                    "review_sha256": record["review_sha256"],
                    "gates": newly_approved,
                },
                stage,
            )
        return state

    def approve_expectations(self, run_id: str, scenario_sha256: str) -> dict[str, Any]:
        """Save the expectation approval in one transaction, only before implementation."""
        with closing(self._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                state = self._read_state(db, run_id)
                self._validate_state(state, run_id)
                self._verify_passed_stage(state, "spec")
                newly_approved = expectations.approve(state, scenario_sha256)
                if newly_approved:
                    self._validate_state(state, run_id)
                    self._write_state(db, state)
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
        if newly_approved:
            approval = state["expectation_approval"]
            interventions.note(
                self, state, "expectation_approval",
                {key: approval[key] for key in ("spec_review_sha256", "plan_sha256")}, "spec",
            )
        return state

    @staticmethod
    def operator_approval_status(state: dict[str, Any], stage: str) -> str:
        """Return a bounded approval state after comparing the current chain."""
        if stage not in state.get("approval_requirements", []):
            return "not_required"
        approval = state.get("operator_approvals", {}).get(stage)
        record = state.get("stages", {}).get(stage)
        if not isinstance(approval, dict) or not isinstance(record, dict):
            return "pending"
        expected = {
            "stage": stage,
            "artifact_sha256": record.get("artifact_sha256"),
            "review_sha256": record.get("review_sha256"),
            "prerequisites": record.get("prerequisites"),
        }
        if any(approval.get(key) != value for key, value in expected.items()):
            return "stale"
        return "approved"

    @staticmethod
    def _change_risk_reviews_valid(review: Any, artifact: Any = None) -> bool:
        records = review.get("change_risk_reviews") if isinstance(review, dict) else None
        evidence_items = review.get("evidence") if isinstance(review, dict) else None
        if (
            not isinstance(records, list)
            or len(records) != 2
            or not isinstance(evidence_items, list)
        ):
            return False
        sessions: list[str] = []
        for item in records:
            if (
                not isinstance(item, dict)
                or set(item) != {"verdict", "session_sha256", "evidence_sha256"}
                or item.get("verdict") != "PASS"
                or not isinstance(item.get("session_sha256"), str)
                or not _SHA256_RE.fullmatch(item["session_sha256"])
                or not isinstance(item.get("evidence_sha256"), str)
                or not _SHA256_RE.fullmatch(item["evidence_sha256"])
                or f"change_risk_review_evidence_sha256:{item.get('evidence_sha256')}"
                not in evidence_items
            ):
                return False
            sessions.append(item["session_sha256"])
        worker = artifact.get("agent") if isinstance(artifact, dict) else None
        worker_session = worker.get("session_id") if isinstance(worker, dict) else None
        if not isinstance(worker_session, str):
            return False
        worker_digest = (
            hashlib.sha256(worker_session.encode("utf-8")).hexdigest()
        )
        return (
            len(set(sessions)) == 2
            and worker_digest not in sessions
        )

    @staticmethod
    def change_risk_assessment(state: dict[str, Any]) -> dict[str, Any]:
        """Return bounded validated risk metadata for status and approval checks."""
        record = state.get("stages", {}).get("implement")
        if not isinstance(record, dict) or record.get("status") != "passed":
            return {"status": "not_ready"}
        artifact = record.get("artifact")
        report = artifact.get("change_risk") if isinstance(artifact, dict) else None
        if report is None:
            return {"status": "not_assessed"}
        if not isinstance(artifact, dict) or not isinstance(report, dict):
            return {"status": "invalid"}
        graph_record = state.get("stages", {}).get("graph")
        spec_record = state.get("stages", {}).get("spec")
        graph_artifact = (
            graph_record.get("artifact") if isinstance(graph_record, dict) else None
        )
        spec_artifact = spec_record.get("artifact") if isinstance(spec_record, dict) else None
        if (
            not isinstance(graph_record, dict)
            or graph_record.get("status") != "passed"
            or not isinstance(graph_artifact, dict)
            or not isinstance(spec_record, dict)
            or spec_record.get("status") != "passed"
            or not isinstance(spec_artifact, dict)
        ):
            return {"status": "invalid"}
        edits = artifact.get("edits")
        if not isinstance(edits, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("path"), str)
            for item in edits
        ):
            return {"status": "invalid"}
        changed_paths = sorted(item["path"] for item in edits)
        graph_digest = _digest(graph_artifact)
        edit_digest = _digest(edits)
        spec_recipe_digest = spec_artifact.get("recipe_digest")
        if spec_recipe_digest is None:
            if spec_artifact.get("acceptance_mapping_status") != "unevaluated":
                return {"status": "invalid"}
            recipe_digest = _digest(None)
        elif isinstance(spec_recipe_digest, str) and _SHA256_RE.fullmatch(spec_recipe_digest):
            recipe_digest = spec_recipe_digest
        else:
            return {"status": "invalid"}
        if (
            artifact.get("graph_digest") != graph_digest
            or artifact.get("edit_digest") != edit_digest
            or artifact.get("recipe_digest") != recipe_digest
        ):
            return {"status": "invalid"}
        try:
            from . import risk

            valid = risk.validate_change_risk(
                report,
                base_revision=state.get("revision"),
                graph_digest=graph_digest,
                edit_digest=edit_digest,
                recipe_digest=recipe_digest,
                changed_paths=changed_paths,
            )
            digest = risk.change_risk_digest(report)
        except Exception:
            return {"status": "invalid"}
        if (
            valid is not True
            or not isinstance(digest, str)
            or not _SHA256_RE.fullmatch(digest)
            or report.get("band") not in {"low", "medium", "high", "unknown"}
        ):
            return {"status": "invalid"}
        reasons = report.get("reasons")
        affected = report.get("affected_paths")
        omissions = report.get("omissions")
        if (
            not isinstance(reasons, list)
            or len(reasons) > 20
            or any(not isinstance(item, str) or len(item) > 80 for item in reasons)
            or not isinstance(affected, list)
            or len(affected) > 512
            or any(not isinstance(item, str) or len(item) > 1_024 for item in affected)
            or not isinstance(omissions, list)
            or len(omissions) > 32
            or any(
                not isinstance(item, dict)
                or set(item) != {"reason", "count", "paths", "paths_truncated"}
                or not isinstance(item.get("reason"), str)
                or len(item["reason"]) > 80
                or type(item.get("count")) is not int
                or item["count"] < 1
                or not isinstance(item.get("paths"), list)
                or len(item["paths"]) > 12
                or type(item.get("paths_truncated")) is not bool
                for item in omissions
            )
        ):
            return {"status": "invalid"}
        investigation = report.get("investigation")
        if not isinstance(investigation, dict):
            return {"status": "invalid"}
        return {
            "status": "valid",
            "band": report["band"],
            "reasons": list(reasons),
            "affected_paths": list(affected),
            "omissions": [_status_omission(item) for item in omissions],
            "investigation": {
                "initial_reasons": list(investigation["initial_reasons"]),
                "final_reasons": list(investigation["final_reasons"]),
                "reread_paths": list(investigation["reread_paths"]),
            },
            "sha256": digest,
        }

    @staticmethod
    def risk_approval_status(state: dict[str, Any]) -> str:
        """Derive mandatory approval from the validated risk report, not optional settings."""
        assessment = Store.change_risk_assessment(state)
        if assessment["status"] != "valid":
            return assessment["status"]
        if assessment["band"] not in {"high", "unknown"}:
            return "not_required"
        artifact = state.get("stages", {}).get("implement", {}).get("artifact")
        review = state.get("reviews", {}).get("implement")
        if not Store._change_risk_reviews_valid(review, artifact):
            return "review_required"
        approval = state.get("risk_approvals", {}).get("implement")
        if not isinstance(approval, dict):
            return "pending"
        record = state.get("stages", {}).get("implement", {})
        expected = {
            "stage": "implement",
            "artifact_sha256": record.get("artifact_sha256"),
            "review_sha256": record.get("review_sha256"),
            "prerequisites": record.get("prerequisites"),
            "change_risk_sha256": assessment["sha256"],
        }
        if any(approval.get(key) != value for key, value in expected.items()):
            return "stale"
        return "approved"

    @staticmethod
    def waits_for_approval(state: dict[str, Any]) -> bool:
        """Tell whether the run goes on, or ends, only after a person approves something."""
        if any(state["stages"][name]["status"] == "passed"
               and Store.operator_approval_status(state, name) != "approved"
               for name in state.get("approval_requirements", [])):
            return True
        if any(record["status"] not in {"passed", "pending"} for record in state["stages"].values()):
            return False  # The current stage stopped or runs, so its own result comes first.
        return (Store.risk_approval_status(state) in {"pending", "stale"}
                or expectations.waits_for_approval(state))

    @staticmethod
    def require_current_change_risk_approval(state: dict[str, Any]) -> str:
        """Fail closed for consumers that require an assessed, current implementation."""
        status = Store.risk_approval_status(state)
        if status not in {"not_required", "approved"}:
            raise StateError(f"Implementation change-risk approval is not current ({status})")
        assessment = Store.change_risk_assessment(state)
        if assessment.get("status") == "valid" and assessment.get("omissions"):
            raise StateError(
                "Change-risk coverage is unresolved; operator approval cannot waive it"
            )
        return status

    def _validate_clarification_state(
        self, state: dict[str, Any], expected_run_id: str
    ) -> None:
        """Validate clarification data and its pinned requirements inputs."""
        try:
            record = clarification.validate_record(
                state.get("clarification"), expected_run_id
            )
        except clarification.ClarificationError as exc:
            raise StateError("Clarification state is invalid") from exc
        if (
            record["binding"]["revision"] != state.get("revision")
            or record["binding"]["issue_sha256"] != state.get("issue_sha256")
            or state.get("issue") is None
        ):
            raise StateError("Clarification binding differs from the pinned run inputs")
        stages = state.get("stages")
        if not isinstance(stages, dict):
            raise StateError("Clarification prerequisites are unavailable")
        expected_prerequisites: dict[str, str] = {}
        for prior_stage in STAGES[: STAGES.index("requirements")]:
            prior = stages.get(prior_stage)
            digest = prior.get("artifact_sha256") if isinstance(prior, dict) else None
            if (
                not isinstance(prior, dict)
                or prior.get("status") != "passed"
                or not isinstance(digest, str)
                or not _SHA256_RE.fullmatch(digest)
            ):
                raise StateError("Clarification requires passed analyze and graph stages")
            expected_prerequisites[prior_stage] = digest
        if record["binding"]["prerequisites"] != expected_prerequisites:
            raise StateError("Clarification prerequisites are stale")
        if record != state.get("clarification"):
            raise StateError("Clarification state is not normalized")
        if "codekb_uses" in record and not codekb_draft.valid_paused_uses(
            record["codekb_uses"], "requirements", state.get("codekb_reference")
        ):
            raise StateError("Clarification CodeKB record is invalid")

    def record_clarification_answer(
        self,
        run_id: str,
        question_id: str,
        answer: str,
        binding: dict[str, Any],
    ) -> dict[str, Any]:
        """Atomically save one answer for the exact current question and binding."""
        try:
            safe_answer = clarification.validate_answer(answer)
        except clarification.ClarificationError as exc:
            raise StateError(str(exc)) from exc
        with closing(self._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                state = self._read_state(db, run_id)
                self._validate_state(state, run_id)
                current = state.get("clarification")
                if not isinstance(current, dict):
                    raise StateError("There is no pending clarification question")
                self._validate_clarification_state(state, run_id)
                if current.get("status") != "pending":
                    raise StateError("The clarification question is already answered")
                try:
                    supplied = clarification.make_binding(
                        binding.get("run_id"),
                        binding.get("revision"),
                        binding.get("issue_sha256"),
                        binding.get("intake_sha256"),
                        binding.get("prerequisites"),
                    )
                except (AttributeError, TypeError, clarification.ClarificationError) as exc:
                    raise StateError("Clarification binding is invalid") from exc
                if supplied != current.get("binding"):
                    raise StateError("Clarification binding is stale or belongs to another run")
                try:
                    updated = clarification.answer_record(current, question_id, safe_answer)
                except clarification.ClarificationError as exc:
                    raise StateError(str(exc)) from exc
                state["clarification"] = updated
                self._validate_state(state, run_id)
                self._write_state(db, state)
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
        interventions.note(
            self, state, "clarification_answer", {"question_id": updated["question"]["id"]}, "requirements"
        )
        return {
            "run_id": run_id,
            "status": "answered",
            "question_id": updated["question"]["id"],
            "round": updated["round"],
        }

    @staticmethod
    def _clarification_binding_matches_state(
        record: dict[str, Any], state: dict[str, Any]
    ) -> bool:
        binding = record.get("binding") if isinstance(record, dict) else None
        if not isinstance(binding, dict):
            return False
        expected = {
            "run_id": state.get("run_id"),
            "revision": state.get("revision"),
            "issue_sha256": state.get("issue_sha256"),
            "prerequisites": {
                stage: state.get("stages", {}).get(stage, {}).get("artifact_sha256")
                for stage in STAGES[: STAGES.index("requirements")]
            },
        }
        return all(binding.get(key) == value for key, value in expected.items())

    def _pause_for_clarification(
        self,
        run_id: str,
        stage: str,
        token: str,
        request: clarification.ClarificationRequest,
        pre_attempt_state: dict[str, Any],
    ) -> str:
        if stage != "requirements":
            raise StateError("Only requirements may request operator clarification")
        with closing(self._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                state = self._read_state(db, run_id)
                self._validate_state(state, run_id)
                _record, entry, _lease = self._owned_attempt(state, stage, token)
                if not self._clarification_binding_matches_state(
                    {"binding": request.binding}, state
                ):
                    raise StateError("Clarification request is stale for this run")
                existing = pre_attempt_state.get("clarification")
                if isinstance(existing, dict) and existing.get("binding") != request.binding:
                    raise StateError("Clarification request changed its pinned binding")
                try:
                    pending = clarification.make_pending_record(
                        existing=existing,
                        binding=request.binding,
                        evidence=request.evidence,
                        candidate=request.candidate,
                        question=request.question,
                    )
                except clarification.ClarificationError as exc:
                    raise StateError("Clarification request failed host validation") from exc
                # The attempt is undone below, but the resumed worker gets its candidate.
                uses = list(existing.get("codekb_uses", [])) if isinstance(existing, dict) else []
                if "codekb_use" in entry:
                    uses.append(entry["codekb_use"])
                if uses:
                    pending["codekb_uses"] = _copy_json(uses)

                # Undo this unreviewed attempt exactly. A clarification pause
                # consumes no retry budget and retains prior checks/reviews.
                state["stages"][stage] = _copy_json(
                    pre_attempt_state["stages"][stage]
                )
                for key in ("checks", "reviews"):
                    before = pre_attempt_state.get(key, {})
                    if stage in before:
                        state[key][stage] = _copy_json(before[stage])
                    else:
                        state[key].pop(stage, None)
                state["clarification"] = pending
                self._validate_state(state, run_id)
                self._write_state(db, state)
                db.commit()
                return pending["question"]["id"]
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise

    def run_stage(
        self,
        run_id: str,
        stage: str,
        produce: Callable[[dict[str, Any]], dict[str, Any]],
        review: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
        *,
        self_host: dict[str, Any] | None = None,
        runtime_provider: Callable[[], list[dict[str, Any]]] | None = None,
        event_sink: Callable[[dict[str, Any]], Any] | None = None,
        retry_reason: str | None = None,
        auto_deliverable_sha256: str | None = None,
        stage_retry: _StageRetry | None = None,
        codekb_use: dict[str, str] | None = None,
        workspace_sink: Callable[[Callable[[dict[str, Any]], None]], None] | None = None,
        review_note: Callable[[BaseException | None], str | None] = lambda _exc: None,
    ) -> dict[str, Any]:
        """Run one gated stage with a durable attempt record and fenced ownership.

        ``review_note`` tells what a review of this attempt said when its result is not saved:
        "BLOCK", "unread" for an unknown verdict, "BLOCK unread" for both, or None.
        """
        if stage not in STAGES:
            raise StateError(f"Unknown stage: {stage!r}")
        if not callable(produce) or not callable(review):
            raise StateError("produce and review must be callable")
        if runtime_provider is not None and not callable(runtime_provider):
            raise StateError("runtime_provider must be callable")
        if event_sink is not None and not callable(event_sink):
            raise StateError("event_sink must be callable")
        if retry_reason is not None and retry_reason not in _SAVED_REASON_CODES:
            raise StateError("retry_reason must use a fixed operator reason code")
        if stage_retry is not None:
            if type(stage_retry) is not _StageRetry:
                raise StateError("stage_retry must be a per-call retry context")
            if stage_retry.finalized_timeout_attempt is not None:
                raise StateError("stage_retry must be fresh for each call")

        index = STAGES.index(stage)
        lock_path = self.run_dir(run_id) / "stage.lock"
        token = uuid.uuid4().hex
        token_digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        with _RunFileLock(lock_path), self._ends_attempt(run_id, stage, token, review_note) as unsaved:
            with closing(self._connect(run_id)) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    state = self._read_state(db, run_id)
                    self._validate_state(state, run_id)
                    self._check_self_host_scope(state, self_host)
                    if (
                        stage_retry is not None
                        and stage_retry.expected_timeout_attempt is not None
                    ):
                        expected_attempt = stage_retry.expected_timeout_attempt
                        if not retry_policy.should_retry_transient(
                            state,
                            stage,
                            max_stage_attempts=MAX_STAGE_ATTEMPTS,
                            expected_attempt=expected_attempt,
                        ):
                            raise StateError("Transient timeout retry receipt is stale")
                    if (
                        index > STAGES.index("implement")
                        and state["stages"]["implement"].get("status") == "passed"
                    ):
                        self.require_current_change_risk_approval(state)
                    clarification_state = state.get("clarification")
                    if isinstance(clarification_state, dict):
                        status = clarification_state.get("status")
                        already_passed_prerequisite = (
                            status == "answered"
                            and stage in STAGES[: STAGES.index("requirements")]
                            and state["stages"][stage].get("status") == "passed"
                        )
                        if not already_passed_prerequisite and not (
                            stage == "requirements" and status == "answered"
                        ):
                            raise clarification.ClarificationWait(
                                "Requirements clarification must be answered and resumed first"
                            )
                    stage_state = state["stages"][stage]

                    if stage_state["status"] == "passed":
                        self._verify_passed_stage(state, stage)
                        artifact = _copy_json(stage_state["artifact"])
                        db.commit()
                        return artifact

                    # Nothing in this run can show what that review said, so no later PASS may stand for it,
                    # also not one that 0.15.0 added.
                    refuse_unread_stages(state)

                    if stage_state["status"] == "running":
                        self._mark_interrupted(state, stage, "orphaned_process")

                    repaired_attempt = None
                    if retry_reason == AUTO_REPAIR_REASON:
                        blocked = self._latest_block_entry(stage_state)
                        decision = self._auto_repair_decision(
                            db, state, stage,
                            deliverable=blocked is not None
                            and auto_deliverable_sha256 == blocked.get("review_sha256"),
                        )
                        if decision is None or decision[0] != "continue":
                            if stage_state["status"] == "interrupted":
                                self._write_state(db, state)
                                db.commit()
                            raise StateError(f"Automatic repair of stage {stage} is not allowed")
                        repaired_attempt = (
                            retry_policy.pending_test_failure(stage_state.get("history")) or blocked
                        )["attempt"]

                    if stage_state["attempts"] >= MAX_STAGE_ATTEMPTS:
                        if stage_state["status"] == "interrupted":
                            self._write_state(db, state)
                            db.commit()
                        raise StateError(
                            f"Stage {stage} exhausted its {MAX_STAGE_ATTEMPTS}-attempt budget; start a fresh run"
                        )

                    try:
                        prerequisites = self._prerequisite_digests(state, index)
                        if index >= STAGES.index("requirements") and state["issue"] is None:
                            raise StateError("An issue must be bound before requirements")
                    except StateError as exc:
                        self._record_failure(state, stage, exc)
                        self._write_state(db, state)
                        db.commit()
                        self._save_attempt_factory(db, stage, state["stages"][stage]["history"][-1])
                        self._emit_event(event_sink, run_id, stage, state["stages"][stage]["attempts"], "failed")
                        raise

                    callback_state = _copy_json(state)
                    attempt = self._begin_attempt(
                        state,
                        stage,
                        token,
                        token_digest,
                        prerequisites,
                        codekb_use,
                    )
                    self._write_state(db, state)
                    if repaired_attempt is not None:
                        # With the attempt, so that neither is saved without the other.
                        self._save_auto_repair(
                            db, stage, repaired_attempt,
                            state["stages"][stage]["history"][-1]["started_at_ms"], "continue", decision[1])
                    db.commit()
                    unsaved.attempt = attempt
                    self._save_attempt_factory(db, stage, state["stages"][stage]["history"][-1])
                except Exception:
                    if db.in_transaction:
                        db.rollback()
                    raise

            self._emit_event(event_sink, run_id, stage, attempt, "started")
            with _LeaseHeartbeat(self, run_id, stage, token):
                artifact: dict[str, Any] | None = None
                artifact_digest: str | None = None
                stable_digest: str | None = None
                edit_digest: str | None = None
                regeneration: dict[str, Any] | None = None
                try:
                    if retry_reason not in (None, AUTO_REPAIR_REASON):
                        # Before any model call, and where an interrupt still ends the attempt.
                        interventions.note_retry(self, state, stage, retry_reason)
                    if workspace_sink is not None:
                        workspace_sink(functools.partial(self._save_workspace_record, run_id, stage, token))
                    artifact = self._artifact(produce(_copy_json(callback_state)))
                    artifact_digest = _digest(artifact)
                    stable_digest = _stable_artifact_digest(artifact)
                    edit_digest = artifact.get("edit_digest") if stage == "implement" else None
                    blocked_artifacts = self._blocked_artifacts(callback_state, stage)
                    prior_block = blocked_artifacts[-1] if blocked_artifacts else None
                    if prior_block is not None:
                        accepted_digests = _accepted_stable_digests(artifact)
                        if any(
                            item.get("artifact_stable_sha256") in accepted_digests
                            or (
                                item.get("artifact_stable_sha256") is None
                                and item.get("artifact_sha256") == artifact_digest
                            )
                            for item in blocked_artifacts
                        ):
                            raise BlockedArtifactReplayError(artifact_digest, stable_digest)
                        if retry_reason is None:
                            raise RetryReasonRequiredError(artifact_digest, stable_digest)
                        if (
                            retry_reason == "review_feedback_applied"
                            and not (
                                prior_block.get("feedback_ids")
                                or prior_block.get("failed_check_ids")
                            )
                        ):
                            raise RetryReasonRequiredError(artifact_digest, stable_digest)
                        regeneration = {
                            "prior_block_attempt": prior_block["attempt"],
                            "prior_review_sha256": prior_block["review_sha256"],
                            "prior_artifact_sha256": prior_block["artifact_sha256"],
                            "prior_artifact_stable_sha256": prior_block.get("artifact_stable_sha256"),
                            "artifact_sha256": artifact_digest,
                            "artifact_stable_sha256": stable_digest,
                            "reason_code": retry_reason,
                        }
                    self._record_candidate_identity(
                        run_id,
                        stage,
                        token,
                        artifact_digest,
                        stable_digest,
                        regeneration,
                        edit_digest,
                    )
                    graph_context_token = None
                    if stage == "graph":
                        graph_context_token = _GRAPH_RECHECK_CONTEXT.set(
                            {
                                "store": self,
                                "run_id": run_id,
                                "stage": stage,
                                "attempt": attempt,
                                "token": token,
                                "callback_state": _copy_json(callback_state),
                            }
                        )
                    try:
                        review_value = review(
                            _copy_json(artifact), _copy_json(callback_state)
                        )
                    finally:
                        if graph_context_token is not None:
                            _GRAPH_RECHECK_CONTEXT.reset(graph_context_token)
                    review_state = self._review(review_value, artifact)
                    # Reviewer text never enters the run state, which status and reports read.
                    findings = review_state.pop("implement_findings", None)
                    notes = review_state.pop("review_notes", None)
                    advisories = review_state.pop("review_advisories", None)
                    repair_projection = None
                    if stage == "spec" and "spec_repair_findings" in review_state:
                        requirements_stage = callback_state.get("stages", {}).get("requirements", {})
                        requirements_artifact = (
                            requirements_stage.get("artifact")
                            if isinstance(requirements_stage, dict)
                            else None
                        )
                        repair_projection = spec_acceptance_mapping_projection(
                            artifact, requirements_artifact
                        )
                    review_attempt = _review_attempt_record(
                        review_state, stage, repair_projection
                    )
                except clarification.ClarificationRequest as exc:
                    try:
                        question_id_value = self._pause_for_clarification(
                            run_id,
                            stage,
                            token,
                            exc,
                            callback_state,
                        )
                    except BaseException as pause_error:
                        self._finalize_failed_attempt(
                            run_id,
                            stage,
                            token,
                            pause_error,
                            [],
                            interrupted=isinstance(pause_error, (KeyboardInterrupt, SystemExit)),
                            artifact_digest=None,
                            stable_digest=None,
                            regeneration=None,
                        )
                        unsaved.attempt = None
                        state = self.load(run_id)
                        self._emit_event(
                            event_sink,
                            run_id,
                            stage,
                            attempt,
                            "failed",
                        )
                        if isinstance(pause_error, StateError):
                            raise pause_error
                        raise StateError("Clarification pause could not be persisted") from pause_error
                    unsaved.attempt = None
                    self._emit_event(event_sink, run_id, stage, attempt, "waiting")
                    raise clarification.ClarificationPaused(question_id_value)
                except BaseException as exc:
                    runtime_records = self._runtime_records(runtime_provider, stage)
                    interrupted = isinstance(exc, (KeyboardInterrupt, SystemExit))
                    try:
                        persisted_failure_class = self._finalize_failed_attempt(
                            run_id,
                            stage,
                            token,
                            exc,
                            runtime_records,
                            interrupted=interrupted,
                            artifact_digest=artifact_digest,
                            stable_digest=stable_digest,
                            edit_digest=edit_digest,
                            regeneration=regeneration,
                            review_note=review_note(exc),
                        )
                    except Exception:
                        if not interrupted:
                            raise
                        raise exc from None
                    unsaved.attempt = None
                    state = self.load(run_id)
                    terminal = state["stages"][stage]["status"]
                    self._emit_event(
                        event_sink,
                        run_id,
                        stage,
                        attempt,
                        "failed" if terminal == "interrupted" else terminal,
                    )
                    if interrupted:
                        raise
                    if (
                        stage_retry is not None
                        and persisted_failure_class == "model_timeout"
                        and attempt < MAX_STAGE_ATTEMPTS
                    ):
                        stage_retry.finalized_timeout_attempt = attempt
                    if isinstance(exc, StateError):
                        raise
                    raise StateError(f"Stage {stage} failed: {_cause(exc)['message']}") from exc

            runtime_records = self._runtime_records(runtime_provider, stage)
            assert artifact is not None and artifact_digest is not None and stable_digest is not None
            review_digest = _digest(review_state)
            evidence_record = {
                "stage": stage,
                "attempt": attempt,
                "session_id": review_state["session_id"],
                "items": list(review_state["evidence"]),
            }
            blocked = review_state["verdict"] == "BLOCK"
            self._finalize_reviewed_attempt(
                run_id,
                stage,
                token,
                artifact,
                review_state,
                review_attempt,
                artifact_digest,
                stable_digest,
                review_digest,
                prerequisites,
                runtime_records,
                evidence_record,
                regeneration,
                review_note(None),
                # Passed only when there is something, which only an implement review gives.
                **({} if findings is None else {"implement_findings": findings}),
                **({} if notes is None else {"review_notes": notes}),
                **({} if not advisories else {"review_advisories": advisories}),
            )
            unsaved.attempt = None
            self._emit_event(
                event_sink,
                run_id,
                stage,
                attempt,
                "blocked" if blocked else "passed",
            )
            if blocked:
                raise StateError(f"Stage {stage} blocked by review")
            return _copy_json(artifact)

    @contextlib.contextmanager
    def _ends_attempt(
        self, run_id: str, stage: str, token: str, review_note: Callable[[BaseException | None], str | None]
    ) -> Iterator[SimpleNamespace]:
        """End the attempt if an error or interrupt left it unsaved, so that what its review said is not lost.

        If that fails too, the error that goes on has ``unsaved_result``, and the CLI says so.
        """
        unsaved = SimpleNamespace(attempt=None)
        try:
            yield unsaved
        except BaseException as exc:
            if unsaved.attempt is None:
                raise
            ending, saved = exc, False
            for _ in (1, 2):  # an interrupt can still come while the first error is being saved
                try:
                    saved = self._end_attempt(run_id, stage, token, unsaved.attempt, ending, review_note(ending))
                    break
                except (KeyboardInterrupt, SystemExit) as interrupt:
                    ending = interrupt
                except Exception:
                    break
            ending.unsaved_result = not saved
            if ending is exc:
                raise
            raise ending

    def _end_attempt(
        self, run_id: str, stage: str, token: str, attempt: int, exc: BaseException, review_note: str | None
    ) -> bool:
        """Save the end of an attempt, unless it is saved. Tell whether it is, and not discarded by another owner."""
        record = self.load(run_id)["stages"][stage]
        lease = record.get("active_lease")
        if isinstance(lease, dict) and lease.get("token") == token:
            self._finalize_failed_attempt(
                run_id, stage, token, exc, [], interrupted=isinstance(exc, (KeyboardInterrupt, SystemExit)),
                review_note=review_note)
            return True
        # A pause for a clarification takes the attempt back.
        return all(entry.get("cause_code") != "orphaned_process" for entry in record["history"][attempt - 1:attempt])

    @staticmethod
    def _runtime_records(
        provider: Callable[[], list[dict[str, Any]]] | None, stage: str
    ) -> list[dict[str, Any]]:
        if provider is None:
            return []
        try:
            from .runtime_profile import project_call_records

            value = provider()
            return project_call_records(value, stage=stage)
        except Exception:
            return []

    @staticmethod
    def _emit_event(
        sink: Callable[[dict[str, Any]], Any] | None,
        run_id: str,
        stage: str,
        attempt: int,
        status: str,
    ) -> None:
        if sink is None:
            return
        try:
            from .events import make_event

            sink(make_event(run_id, stage, attempt, status))
        except Exception:
            # Optional operational output must not change any stage gate.
            return

    def _begin_attempt(
        self,
        state: dict[str, Any],
        stage: str,
        token: str,
        token_digest: str,
        prerequisites: dict[str, str],
        codekb_use: dict[str, str] | None = None,
    ) -> int:
        record = state["stages"][stage]
        attempt = record["attempts"] + 1
        started_at_ms = int(time.time() * 1_000)
        history = list(record["history"])
        entry: dict[str, Any] = {
            "attempt": attempt,
            "status": "running",
            "started_at_ms": started_at_ms,
            "token_sha256": token_digest,
            "prerequisites": prerequisites,
        }
        prior_block = self._latest_block_feedback(state, stage)
        if prior_block is not None:
            entry["prior_block"] = prior_block
        if codekb_use is not None:
            if not codekb_draft.valid_stage_use(codekb_use, stage, state.get("codekb_reference")):
                raise StateError("CodeKB use record is invalid")
            # Kept beside the artifact, not in it: other reference material does
            # not turn an artifact that was blocked into a new one.
            entry["codekb_use"] = dict(codekb_use)
        paused = state.get("clarification")
        if stage == "requirements" and isinstance(paused, dict) and "codekb_uses" in paused:
            # The clarification record is removed when the stage passes.
            entry["codekb_paused_uses"] = _copy_json(paused["codekb_uses"])
        history.append(entry)
        state["checks"].pop(stage, None)
        state["reviews"].pop(stage, None)
        record.clear()
        record.update(
            {
                "status": "running",
                "attempts": attempt,
                "history": history,
                "active_lease": {
                    "token": token,
                    "token_sha256": token_digest,
                    "owner_pid": os.getpid(),
                    "started_at_ms": started_at_ms,
                    "expires_at_ms": started_at_ms + _STAGE_LEASE_SECONDS * 1_000,
                },
            }
        )
        return attempt

    @staticmethod
    def _latest_block_entry(record: dict[str, Any]) -> dict[str, Any] | None:
        return next(
            (item for item in reversed(record.get("history", [])) if item.get("status") == "blocked"), None)

    def _auto_repair_decision(
        self, db: sqlite3.Connection, state: dict[str, Any], stage: str, *, deliverable: bool
    ) -> tuple[str, str] | None:
        record = state["stages"][stage]
        history = record.get("history", [])
        continued_from = None
        if history and self._has_auto_repair_table(db):
            row = db.execute(
                f"SELECT blocked_attempt FROM {_AUTO_REPAIR_TABLE} "
                "WHERE stage = ? AND next_started_at_ms = ? AND decision = 'continue'",
                (stage, history[-1].get("started_at_ms")),
            ).fetchone()
            continued_from = row[0] if row is not None else None
        blocked = [item for item in history if item.get("status") == "blocked"]
        return retry_policy.auto_repair_decision(
            record, max_attempts=MAX_STAGE_ATTEMPTS, last_review=state["reviews"].get(stage),
            deliverable=deliverable, continued_from=continued_from,
            previous_failed=self._read_blocked_checks(db, stage, blocked[-2]) if len(blocked) > 1 else None)

    @staticmethod
    def _save_blocked_checks(
        db: sqlite3.Connection, stage: str, entry: dict[str, Any], checks: list[dict[str, Any]],
    ) -> None:
        """Keep the failed check IDs that the history cannot hold. IDs only, never reviewer text."""
        failed = list(dict.fromkeys(item["id"] for item in checks if item["passed"] is False))
        if len(failed) <= len(entry["failed_check_ids"]):
            return
        db.execute(
            f"CREATE TABLE IF NOT EXISTS {_BLOCKED_CHECKS_TABLE} "
            "(stage TEXT NOT NULL, attempt INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY (stage, attempt))")
        db.execute(
            f"INSERT OR REPLACE INTO {_BLOCKED_CHECKS_TABLE} VALUES (?, ?, ?)",
            (stage, entry["attempt"], _json_text(failed, sort_keys=False)))

    @staticmethod
    def _read_blocked_checks(db: sqlite3.Connection, stage: str, entry: dict[str, Any]) -> set[str] | None:
        """Return every failed check ID of a BLOCK, or None when only the history list is known."""
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (_BLOCKED_CHECKS_TABLE,)
        ).fetchone() is None:
            return None
        row = db.execute(
            f"SELECT payload FROM {_BLOCKED_CHECKS_TABLE} WHERE stage = ? AND attempt = ?",
            (stage, entry.get("attempt")),
        ).fetchone()
        try:
            failed = json.loads(row[0]) if row is not None else None
        except (TypeError, ValueError):
            return None
        saved = entry.get("failed_check_ids")
        # A record that does not extend the history list belongs to another attempt.
        if (
            not isinstance(failed, list)
            or not isinstance(saved, list)
            or not all(isinstance(item, str) for item in failed)
            or failed[:len(saved)] != saved
        ):
            return None
        return set(failed)

    @staticmethod
    def _save_attempt_factory(db: sqlite3.Connection, stage: str, entry: dict[str, Any]) -> None:
        """Record which Factory runs an attempt that is already saved. A failure here never stops the stage."""
        try:
            with db:
                db.execute(
                    f"CREATE TABLE IF NOT EXISTS {_ATTEMPT_FACTORY_TABLE} (stage TEXT NOT NULL, "
                    "attempt INTEGER NOT NULL, started_at_ms INTEGER, version TEXT NOT NULL, "
                    "source_sha256 TEXT NOT NULL, PRIMARY KEY (stage, attempt))")
                # A clarification pause takes its attempt back, so the number can come again.
                db.execute(
                    f"INSERT OR REPLACE INTO {_ATTEMPT_FACTORY_TABLE} VALUES (?, ?, ?, ?, ?)",
                    (stage, entry["attempt"], entry.get("started_at_ms"), *_factory_version()))
        except Exception:
            pass

    @staticmethod
    def _read_attempt_factory(db: sqlite3.Connection) -> dict[tuple[str, int, int | None], tuple[str, str]]:
        """Map (stage, attempt, start time) to the recorded version and digest. Empty for an older run."""
        try:
            return {
                tuple(row[:3]): (row[3], row[4]) for row in db.execute(
                    "SELECT stage, attempt, started_at_ms, version, source_sha256 "
                    f"FROM {_ATTEMPT_FACTORY_TABLE}")
            }
        except sqlite3.Error:
            return {}

    @staticmethod
    def _has_auto_repair_table(db: sqlite3.Connection) -> bool:
        return db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (_AUTO_REPAIR_TABLE,)
        ).fetchone() is not None

    @staticmethod
    def _save_auto_repair(
        db: sqlite3.Connection, stage: str, blocked_attempt: int, next_started_at_ms: int,
        decision: str, code: str,
    ) -> None:
        """Record a decision. Fixed codes only, never reviewer text."""
        db.execute(
            f"CREATE TABLE IF NOT EXISTS {_AUTO_REPAIR_TABLE} (stage TEXT NOT NULL, "
            "blocked_attempt INTEGER NOT NULL, next_started_at_ms INTEGER NOT NULL, decision TEXT NOT NULL, "
            "code TEXT NOT NULL, PRIMARY KEY (stage, blocked_attempt, next_started_at_ms))")
        db.execute(
            f"INSERT OR REPLACE INTO {_AUTO_REPAIR_TABLE} VALUES (?, ?, ?, ?, ?)",
            (stage, blocked_attempt, next_started_at_ms, decision, code))

    def resolve_auto_repair(
        self,
        run_id: str,
        stage: str,
        *,
        deliverable: bool,
        deliverable_review_sha256: str | None,
        self_host: dict[str, Any] | None = None,
    ) -> tuple[str, str] | None:
        """Decide on the saved attempts while owning the stage, and record a stop."""
        with _RunFileLock(self.run_dir(run_id) / "stage.lock"):
            with closing(self._connect(run_id)) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    state = self._read_state(db, run_id)
                    self._validate_state(state, run_id)
                    self._check_self_host_scope(state, self_host)
                    record = state["stages"][stage]
                    if record["status"] == "passed":
                        return None
                    refuse_unread_stages(state)
                    if record["status"] == "running":
                        self._mark_interrupted(state, stage, "orphaned_process")
                        self._write_state(db, state)
                    blocked = self._latest_block_entry(record)
                    decision = self._auto_repair_decision(
                        db, state, stage,
                        deliverable=deliverable and blocked is not None
                        and deliverable_review_sha256 == blocked.get("review_sha256"),
                    )
                    if decision is not None and decision[0] == "stop" and blocked is not None:
                        self._save_auto_repair(db, stage, blocked["attempt"], 0, *decision)
                    db.commit()
                    return decision
                except Exception:
                    if db.in_transaction:
                        db.rollback()
                    raise

    def auto_repair_attempts(self, run_id: str) -> set[tuple[str, int]]:
        """Return the stage and start time of every attempt that automatic repair began."""
        with closing(self._connect(run_id, read_only=True)) as db:
            if not self._has_auto_repair_table(db):
                return set()
            return set(db.execute(
                f"SELECT stage, next_started_at_ms FROM {_AUTO_REPAIR_TABLE} WHERE decision = 'continue'"))

    @staticmethod
    def _latest_block_feedback(state: dict[str, Any], stage: str) -> dict[str, Any] | None:
        record = state.get("stages", {}).get(stage)
        history = record.get("history") if isinstance(record, dict) else None
        if not isinstance(history, list):
            return None
        latest = history[-1] if history and isinstance(history[-1], dict) else None
        review = state.get("reviews", {}).get(stage)
        if (
            isinstance(latest, dict)
            and latest.get("status") == "blocked"
            and isinstance(review, dict)
            and review.get("verdict") == "BLOCK"
            and latest.get("review_sha256") == _digest(review)
        ):
            feedback = review.get("feedback_ids", [])
            failed_ids = [
                item.get("id")
                for item in review.get("checks", [])
                if isinstance(item, dict)
                and item.get("passed") is False
                and isinstance(item.get("id"), str)
                and _REVIEW_CHECK_ID_RE.fullmatch(item["id"])
            ][:10]
            return {
                "attempt": latest["attempt"],
                "review_sha256": latest["review_sha256"],
                "reason_code": review.get("reason_code", "other"),
                "feedback_ids": (
                    [
                        item for item in failed_ids
                    ]
                    if review.get("reviewer_verdict") == "PASS"
                    else list(feedback) if isinstance(feedback, list) else []
                ),
                "failed_check_ids": [
                    item for item in failed_ids
                ],
                "feedback_status": review.get("feedback_status", "unidentified" if not feedback else "identified"),
                "feedback_evidence": Store._feedback_evidence(
                    review.get("feedback_registry", []),
                    feedback if isinstance(feedback, list) else [],
                ),
            }
        if isinstance(latest, dict) and latest.get("status") == "failed":
            prior = latest.get("prior_block")
            if isinstance(prior, dict):
                return _copy_json(prior)
        if isinstance(latest, dict) and latest.get("status") == "interrupted":
            prior = latest.get("prior_block")
            if isinstance(prior, dict):
                return _copy_json(prior)
        return None

    @staticmethod
    def _latest_block_artifact(state: dict[str, Any], stage: str) -> dict[str, Any] | None:
        blocked = Store._blocked_artifacts(state, stage)
        return blocked[-1] if blocked else None

    @staticmethod
    def _feedback_evidence(registry: Any, feedback_ids: list[str]) -> list[dict[str, str]]:
        if not isinstance(registry, list):
            return []
        by_id: dict[str, str] = {}
        for item in sorted(
            (entry for entry in registry if isinstance(entry, dict)),
            key=lambda entry: (entry.get("id", ""), entry.get("provenance", "")),
        ):
            identifier = item.get("id")
            provenance = item.get("provenance")
            if (
                isinstance(identifier, str)
                and identifier in feedback_ids
                and identifier not in by_id
                and isinstance(provenance, str)
                and provenance in _FEEDBACK_PROVENANCE_CODES
            ):
                by_id[identifier] = provenance
        return [
            {"id": identifier, "provenance": by_id[identifier]}
            for identifier in feedback_ids
            if identifier in by_id
        ][: _MAX_REVIEW_IDS]

    @staticmethod
    def _blocked_artifacts(state: dict[str, Any], stage: str) -> list[dict[str, Any]]:
        record = state.get("stages", {}).get(stage)
        history = record.get("history") if isinstance(record, dict) else None
        if not isinstance(history, list):
            return []
        result: list[dict[str, Any]] = []
        for entry in reversed(history):
            if not isinstance(entry, dict) or entry.get("status") != "blocked":
                continue
            artifact_digest = entry.get("artifact_sha256")
            review_digest = entry.get("review_sha256")
            if not isinstance(artifact_digest, str) or not isinstance(review_digest, str):
                continue
            feedback = entry.get("feedback_ids", [])
            failed = entry.get("failed_check_ids", [])
            if entry.get("reviewer_verdict") == "PASS":
                feedback = failed
            result.append({
                "attempt": entry["attempt"],
                "artifact_sha256": artifact_digest,
                "artifact_stable_sha256": entry.get("artifact_stable_sha256"),
                "review_sha256": review_digest,
                "reason_code": entry.get("reason_code", "other"),
                "feedback_ids": list(feedback) if isinstance(feedback, list) else [],
                "failed_check_ids": list(failed) if isinstance(failed, list) else [],
            })
        result.reverse()
        return result

    def _record_candidate_identity(
        self,
        run_id: str,
        stage: str,
        token: str,
        artifact_digest: str,
        stable_digest: str,
        regeneration: dict[str, Any] | None,
        edit_digest: str | None,
    ) -> None:
        with closing(self._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                state = self._read_state(db, run_id)
                self._validate_state(state, run_id)
                _record, entry, _lease = self._owned_attempt(state, stage, token)
                entry["candidate_artifact_sha256"] = artifact_digest
                entry["candidate_stable_sha256"] = stable_digest
                if edit_digest is not None:
                    # Kept for every outcome, so later expectations can be compared with it.
                    entry["candidate_edit_sha256"] = edit_digest
                if regeneration is not None:
                    entry["regeneration"] = regeneration
                self._write_state(db, state)
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise

    def _renew_attempt(self, run_id: str, stage: str, token: str) -> None:
        with closing(self._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                state = self._read_state(db, run_id)
                self._validate_state(state, run_id)
                record = state["stages"].get(stage)
                lease = record.get("active_lease") if isinstance(record, dict) else None
                if (
                    not isinstance(lease, dict)
                    or record.get("status") != "running"
                    or lease.get("token") != token
                ):
                    raise StageOwnershipLostError("Stage ownership lease was lost")
                lease["expires_at_ms"] = int(time.time() * 1_000) + _STAGE_LEASE_SECONDS * 1_000
                failures = self._renewal_failures.get(token)
                if failures:
                    record["history"][-1]["lease_renewal_failures"] = failures
                self._write_state(db, state)
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise

    def _mark_interrupted(self, state: dict[str, Any], stage: str, cause_code: str) -> None:
        record = state["stages"][stage]
        lease = record.get("active_lease")
        history = record.get("history")
        if not isinstance(lease, dict) or not isinstance(history, list) or not history:
            raise StateError("Active stage lease is incomplete")
        entry = history[-1]
        if (
            not isinstance(entry, dict)
            or entry.get("status") != "running"
            or entry.get("token_sha256") != lease.get("token_sha256")
        ):
            raise StateError("Active stage lease does not match its attempt")
        entry.pop("token_sha256", None)
        entry["status"] = "interrupted"
        entry["finished_at_ms"] = int(time.time() * 1_000)
        entry["cause_code"] = cause_code
        record.pop("active_lease", None)
        record["status"] = "interrupted"
        record["cause"] = {
            "type": "ProcessInterrupted",
            "message": "The prior stage process ended before saving a result",
        }
        entry["cause"] = _copy_json(record["cause"])

    def _save_workspace_record(
        self, run_id: str, stage: str, token: str, workspace: dict[str, Any]
    ) -> None:
        """Save what a running --workspace attempt sends, so that it survives the process."""
        if not workspace_record_valid(workspace):
            raise StateError("Workspace attempt record is invalid")
        with closing(self._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                state = self._read_state(db, run_id)
                self._validate_state(state, run_id)
                _record, entry, _lease = self._owned_attempt(state, stage, token)
                entry["workspace"] = _copy_json(workspace)
                self._write_state(db, state)
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise

    def _finalize_failed_attempt(
        self,
        run_id: str,
        stage: str,
        token: str,
        exc: BaseException,
        runtime_records: list[dict[str, Any]],
        *,
        interrupted: bool,
        artifact_digest: str | None = None,
        stable_digest: str | None = None,
        edit_digest: str | None = None,
        regeneration: dict[str, Any] | None = None,
        review_note: str | None = None,
    ) -> str | None:
        with closing(self._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                state = self._read_state(db, run_id)
                self._validate_state(state, run_id)
                record, entry, lease = self._owned_attempt(state, stage, token)
                status = "interrupted" if interrupted else "failed"
                notes = (review_note or "").split()
                entry.pop("token_sha256", None)
                entry["status"] = status
                entry["finished_at_ms"] = int(time.time() * 1_000)
                cause = (
                    {
                        "type": type(exc).__name__,
                        "message": (
                            INTERRUPTED_AFTER_BLOCK
                            if "BLOCK" in notes
                            else "Stage execution was interrupted"
                        ),
                    }
                    if interrupted
                    else _cause(exc)
                )
                if "BLOCK" in notes and not interrupted:
                    cause["message"] = f"{cause['message']}. {FAILED_AFTER_BLOCK}"
                if "unread" in notes:
                    cause["message"] = f"{cause['message']}. {REVIEW_UNREAD}"
                entry["cause"] = cause
                if interrupted:
                    entry["cause_code"] = (
                        "keyboard_interrupt" if isinstance(exc, KeyboardInterrupt) else "system_exit"
                    )
                    failure_class = None
                else:
                    failure_class = _stage_failure_class(exc, stage)
                    entry["failure_class"] = failure_class
                    if failure_class == "snapshot_capacity_exceeded" and stage == "preview":
                        capacity = snapshot_capacity_record(getattr(exc, "snapshot_capacity", None))
                        if capacity is None:
                            raise StateError("Snapshot capacity evidence is invalid")
                        entry["snapshot_capacity"] = capacity
                    if failure_class == "issue_scope_incomplete":
                        entry["scope_diagnostic"] = scope_diagnostic_from_error(exc)
                    refs = _failure_reference_ids(exc, failure_class)
                    if refs is not None:
                        entry["reference_ids"] = refs
                if runtime_records:
                    entry["runtime"] = runtime_records
                candidate_digest = artifact_digest or getattr(exc, "factory_artifact_sha256", None)
                candidate_stable = stable_digest or getattr(
                    exc, "factory_stable_artifact_sha256", None
                )
                if isinstance(candidate_digest, str) and _SHA256_RE.fullmatch(candidate_digest):
                    entry["candidate_artifact_sha256"] = candidate_digest
                if isinstance(candidate_stable, str) and _SHA256_RE.fullmatch(candidate_stable):
                    entry["candidate_stable_sha256"] = candidate_stable
                if edit_digest is not None:
                    entry["candidate_edit_sha256"] = edit_digest
                test_failure = getattr(exc, "test_failure", None)
                if stage == "implement" and failure_class == "repository_test_failed" and test_failure:
                    db.execute(
                        f"CREATE TABLE IF NOT EXISTS {_TEST_FAILURE_TABLE} ("
                        "attempt INTEGER PRIMARY KEY, payload TEXT NOT NULL)"
                    )
                    db.execute(
                        f"INSERT OR REPLACE INTO {_TEST_FAILURE_TABLE} VALUES (?, ?)",
                        (entry["attempt"], _json_text(
                            {**test_failure, "edits": _bounded_candidate_edits(test_failure.get("edits"))},
                            sort_keys=True,
                        )),
                    )
                if stage == "implement" and failure_class == "edit_rejected":
                    refusal = _bound_edit_refusal(state, entry, getattr(exc, "edit_refusal", None))
                    if refusal is not None:
                        entry["edit_refusal"] = refusal
                if regeneration is not None:
                    entry["regeneration"] = regeneration
                record.pop("active_lease", None)
                record["status"] = status
                record["cause"] = cause
                state["checks"].pop(stage, None)
                state["reviews"].pop(stage, None)
                self._write_state(db, state)
                db.commit()
                return failure_class
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise

    def _owned_attempt(
        self, state: dict[str, Any], stage: str, token: str
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        record = state["stages"].get(stage)
        lease = record.get("active_lease") if isinstance(record, dict) else None
        history = record.get("history") if isinstance(record, dict) else None
        token_digest = hashlib.sha256(token.encode("ascii")).hexdigest()
        if (
            not isinstance(record, dict)
            or record.get("status") != "running"
            or not isinstance(lease, dict)
            or lease.get("token") != token
            or lease.get("token_sha256") != token_digest
            or not isinstance(history, list)
            or not history
            or not isinstance(history[-1], dict)
            or history[-1].get("status") != "running"
            or history[-1].get("token_sha256") != token_digest
        ):
            raise StageOwnershipLostError("Stage ownership lease was lost")
        failures = self._renewal_failures.get(token)
        if failures:
            history[-1]["lease_renewal_failures"] = failures
        return record, history[-1], lease

    def _finalize_reviewed_attempt(
        self,
        run_id: str,
        stage: str,
        token: str,
        artifact: dict[str, Any],
        review_state: dict[str, Any],
        review_attempt: dict[str, Any] | None,
        artifact_digest: str,
        stable_digest: str,
        review_digest: str,
        prerequisites: dict[str, str],
        runtime_records: list[dict[str, Any]],
        evidence_record: dict[str, Any],
        regeneration: dict[str, Any] | None,
        review_note: str | None = None,
        implement_findings: Any = None,
        review_notes: Any = None,
        review_advisories: Any = None,
    ) -> None:
        with closing(self._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                state = self._read_state(db, run_id)
                self._validate_state(state, run_id)
                record, entry, _lease = self._owned_attempt(state, stage, token)
                blocked = review_state["verdict"] == "BLOCK"
                checkpoint_value = entry.get("graph_recheck_pending")
                audit_value = review_state.get("graph_recheck")
                outstanding = _graph_recheck_history_pending(state)
                if stage == "graph":
                    if checkpoint_value is None:
                        if audit_value is not None or outstanding is not None:
                            raise StateError(
                                "A pending graph recheck must be rebound before final review"
                            )
                    else:
                        checkpoint = _graph_recheck_pending_record(
                            checkpoint_value,
                            run_id=run_id,
                            attempt=entry["attempt"],
                            candidate_digest=artifact_digest,
                        )
                        if audit_value is None:
                            raise StateError("Graph recheck final review is missing its audit")
                        audit = _graph_recheck_audit_record(audit_value, review_state)
                        registry = _feedback_registry_record(
                            review_state.get("feedback_registry"), "graph"
                        )
                        if (
                            audit["ids"] != checkpoint["ids"]
                            or audit["excluded_session_sha256"]
                            != checkpoint["excluded_session_sha256"]
                            or _digest(registry) != checkpoint["registry_sha256"]
                            or outstanding != checkpoint
                        ):
                            raise StateError(
                                "Graph recheck final review differs from its checkpoint"
                            )
                elif checkpoint_value is not None or audit_value is not None:
                    raise StateError("Graph recheck metadata cannot be saved on this stage")
                entry.pop("token_sha256", None)
                entry["status"] = "blocked" if blocked else "passed"
                entry["finished_at_ms"] = int(time.time() * 1_000)
                entry["artifact_sha256"] = artifact_digest
                entry["artifact_stable_sha256"] = stable_digest
                entry["review_sha256"] = review_digest
                entry["prerequisites"] = prerequisites
                entry.pop("candidate_artifact_sha256", None)
                entry.pop("candidate_stable_sha256", None)
                if regeneration is not None:
                    entry["regeneration"] = regeneration
                if blocked:
                    entry["cause"] = {
                        "type": "ReviewBlocked",
                        "message": "Independent review or deterministic gate blocked this stage",
                    }
                    if "unread" in (review_note or "").split():
                        entry["cause"]["message"] += f". {REVIEW_UNREAD}"
                    if stage == "spec":
                        requirements_artifact = (
                            state.get("stages", {}).get("requirements", {}).get("artifact")
                            if isinstance(state.get("stages", {}).get("requirements"), dict)
                            else None
                        )
                        projection = _build_blocked_spec_mapping_projection(
                            artifact,
                            requirements_artifact,
                            review_state.get("checks"),
                            attempt=entry["attempt"],
                            artifact_digest=artifact_digest,
                        )
                        if projection is not None:
                            entry["spec_mapping_projection"] = projection
                if review_attempt is not None:
                    entry.update(_copy_json(review_attempt))
                    if "spec_repair_findings" in review_attempt:
                        projection = entry.get("spec_mapping_projection")
                        if not isinstance(projection, dict):
                            raise StateError(
                                "Specification repair findings require a validated blocked mapping"
                            )
                        entry["spec_repair_binding"] = {
                            "attempt": entry["attempt"],
                            "artifact_sha256": entry["artifact_sha256"],
                            "review_sha256": entry["review_sha256"],
                            "recipe_digest": projection["recipe_digest"],
                            "plan_sha256": projection["plan_sha256"],
                            "projection_sha256": projection["projection_sha256"],
                            "findings_sha256": _digest(entry["spec_repair_findings"]),
                        }
                        spec_repair_context(entry)
                    if _REQUIREMENT_REPAIR_HISTORY_FIELD in review_attempt:
                        repair = normalize_requirement_repair(
                            review_attempt[_REQUIREMENT_REPAIR_HISTORY_FIELD]
                        )
                        issue_sha256 = state.get("issue_sha256")
                        if not isinstance(issue_sha256, str) or not _SHA256_RE.fullmatch(
                            issue_sha256
                        ):
                            raise StateError(
                                "Requirement repair evidence requires a bound issue"
                            )
                        candidate_rows = _requirement_candidate_rows(artifact)
                        binding = _requirement_binding_record(
                            run_id=run_id,
                            revision=state["revision"],
                            issue_sha256=issue_sha256,
                            attempt=entry["attempt"],
                            repair=repair,
                            artifact_sha256=entry["artifact_sha256"],
                            review_sha256=entry["review_sha256"],
                            candidate_rows=candidate_rows,
                        )
                        available = bool(candidate_rows)
                        entry[_REQUIREMENT_REPAIR_HISTORY_FIELD] = (
                            _requirement_repair_history_record(
                                entry, binding, available=available
                            )
                        )
                        if available:
                            self._ensure_requirement_evidence_table(db)
                            db.execute(
                                f"INSERT INTO {_REQUIREMENT_EVIDENCE_TABLE} "
                                "(attempt, payload) VALUES (?, ?)",
                                (
                                    entry["attempt"],
                                    _json_text(binding, sort_keys=True),
                                ),
                            )
                if stage == "implement" and blocked:
                    rejection = _implement_rejection_record(
                        run_id=run_id,
                        revision=state["revision"],
                        attempt=entry["attempt"],
                        artifact_sha256=entry["artifact_sha256"],
                        review_sha256=entry["review_sha256"],
                        artifact=artifact,
                        findings=implement_findings,
                    )
                    db.execute(
                        f"CREATE TABLE IF NOT EXISTS {_IMPLEMENT_REJECTION_TABLE} ("
                        "attempt INTEGER PRIMARY KEY, payload TEXT NOT NULL)"
                    )
                    db.execute(
                        f"INSERT OR REPLACE INTO {_IMPLEMENT_REJECTION_TABLE} "
                        "(attempt, payload) VALUES (?, ?)",
                        (entry["attempt"], _json_text(rejection, sort_keys=True)),
                    )
                if stage != "implement" and blocked:
                    notes_record = _review_notes_record(
                        run_id=run_id,
                        revision=state["revision"],
                        stage=stage,
                        attempt=entry["attempt"],
                        artifact_sha256=entry["artifact_sha256"],
                        review_sha256=entry["review_sha256"],
                        artifact=artifact,
                        notes=review_notes,
                    )
                    db.execute(
                        f"CREATE TABLE IF NOT EXISTS {_REVIEW_NOTES_TABLE} ("
                        "stage TEXT NOT NULL, attempt INTEGER NOT NULL, payload TEXT NOT NULL, "
                        "PRIMARY KEY (stage, attempt))"
                    )
                    db.execute(
                        f"INSERT OR REPLACE INTO {_REVIEW_NOTES_TABLE} "
                        "(stage, attempt, payload) VALUES (?, ?, ?)",
                        (stage, entry["attempt"], _json_text(notes_record, sort_keys=True)),
                    )
                advisories = bounded_review_advisories(review_advisories, MAX_ATTEMPT_ADVISORIES)
                if advisories and stage in ADVISORY_STAGES and "review_advisories" in state:
                    # Kept for a PASS too, outside the run state, which status and reports read.
                    advisory_record = _review_advisories_record(
                        run_id=run_id,
                        revision=state["revision"],
                        stage=stage,
                        attempt=entry["attempt"],
                        artifact_sha256=entry["artifact_sha256"],
                        review_sha256=entry["review_sha256"],
                        advisories=advisories,
                    )
                    db.execute(
                        f"CREATE TABLE IF NOT EXISTS {_REVIEW_ADVISORIES_TABLE} ("
                        "stage TEXT NOT NULL, attempt INTEGER NOT NULL, payload TEXT NOT NULL, "
                        "PRIMARY KEY (stage, attempt))"
                    )
                    db.execute(
                        f"INSERT OR REPLACE INTO {_REVIEW_ADVISORIES_TABLE} "
                        "(stage, attempt, payload) VALUES (?, ?, ?)",
                        (stage, entry["attempt"], _json_text(advisory_record, sort_keys=True)),
                    )
                if blocked and review_attempt is not None:
                    self._save_blocked_checks(db, stage, entry, review_state["checks"])
                if runtime_records:
                    entry["runtime"] = runtime_records
                record.pop("active_lease", None)
                record["status"] = "blocked" if blocked else "passed"
                state["checks"][stage] = _copy_json(review_state.get("checks", []))
                state["reviews"][stage] = review_state
                if blocked:
                    record["cause"] = entry["cause"]
                else:
                    record.pop("cause", None)
                    record.update(
                        {
                            "artifact": artifact,
                            "artifact_sha256": artifact_digest,
                            "review_sha256": review_digest,
                            "prerequisites": prerequisites,
                        }
                    )
                    if stage == "requirements":
                        state.pop("clarification", None)
                state["evidence"].append(evidence_record)
                self._write_state(db, state)
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise

    def _path_for(self, run_id: str) -> Path:
        if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
            raise StateError("run_id must be a lowercase 32-character UUID hex value")
        run_dir = self.runs_dir / run_id
        if run_dir.is_symlink():
            raise StateError("Run directory must not be a symlink")
        try:
            if run_dir.resolve().parent != self.runs_dir.resolve():
                raise StateError("Run directory escapes state_dir")
        except OSError as exc:
            raise StateError(f"Cannot resolve run directory: {exc}") from exc
        return run_dir

    @staticmethod
    def _check_self_host_scope(
        state: dict[str, Any], supplied: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """Check an immutable persisted scope before any operation can reuse it."""
        if state["schema_version"] == _SCHEMA_VERSION:
            if supplied is not None:
                raise StateError("Cannot add a self-host scope to an existing v1 run")
            return None
        if supplied is None:
            raise StateError("Self-host scope must be supplied for this run")
        try:
            expected = _self_host.validate_record(state["self_host_scope"])
            actual = _self_host.validate_record(supplied)
        except _self_host.SelfHostError as exc:
            raise StateError(str(exc)) from exc
        if actual != expected:
            raise StateError("Self-host scope is immutable for this run")
        return expected

    def _connect(self, run_id: str, *, read_only: bool = False) -> sqlite3.Connection:
        run_dir = self.run_dir(run_id)
        db_path = run_dir / _DB_NAME
        try:
            if read_only:
                # mode=ro prevents a vanished database from being recreated by
                # a read-only receipt/status lookup after the path check.
                db = sqlite3.connect(
                    f"{db_path.as_uri()}?mode=ro",
                    timeout=_BUSY_TIMEOUT_MS / 1_000,
                    uri=True,
                )
            else:
                db = sqlite3.connect(db_path, timeout=_BUSY_TIMEOUT_MS / 1_000)
            db.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
            return db
        except sqlite3.Error as exc:
            if "db" in locals():
                db.close()
            raise StateError(f"Cannot open state for run {run_id}: {exc}") from exc

    def _read_state(self, db: sqlite3.Connection, run_id: str) -> dict[str, Any]:
        try:
            row = db.execute("SELECT payload FROM state WHERE id = 1").fetchone()
            if row is None:
                raise StateError("Run state record is missing")
            state = json.loads(row[0])
        except (sqlite3.Error, json.JSONDecodeError) as exc:
            raise StateError(f"Cannot read run state: {exc}") from exc
        if not isinstance(state, dict):
            raise StateError("Run state must be a JSON object")
        if state.get("run_id") != run_id:
            raise StateError("Run state ID does not match its directory")
        return state

    @staticmethod
    def _write_state(db: sqlite3.Connection, state: dict[str, Any]) -> None:
        try:
            payload = _json_text(state, sort_keys=False)
            cursor = db.execute("UPDATE state SET payload = ? WHERE id = 1", (payload,))
            if cursor.rowcount == 0:
                raise StateError("Run state record is missing")
        except sqlite3.Error as exc:
            raise StateError(f"Cannot write run state: {exc}") from exc

    def _artifact(self, value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise StateError("Stage artifact must be a JSON object")
        artifact = _copy_json(value)
        agent = artifact.get("agent")
        if isinstance(agent, dict) and "session_id" in agent:
            _nonempty_text(agent["session_id"], "artifact agent session_id")
        return artifact

    def _review(self, value: Any, artifact: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise StateError("Review result must be a JSON object")
        result = _copy_json(value)
        verdict = result.get("verdict")
        if not isinstance(verdict, str) or verdict not in {"PASS", "BLOCK"}:
            raise StateError("Review verdict must be PASS or BLOCK")
        session_id = _nonempty_text(result.get("session_id"), "review session_id")
        evidence = result.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            raise StateError("Review evidence must be a nonempty list")
        for item in evidence:
            _nonempty_text(item, "review evidence item")
        checks = result.get("checks", [])
        if not isinstance(checks, list):
            raise StateError("Review checks must be a list")
        failed_checks = []
        for item in checks:
            if not isinstance(item, dict) or type(item.get("passed")) is not bool:
                raise StateError("Review check verdicts must be booleans")
            if item["passed"] is False:
                failed_checks.append(item)
        if verdict == "PASS" and failed_checks:
            raise StateError("A review with failed deterministic checks cannot PASS")
        if not isinstance(result.get("evidence"), list):
            raise StateError("Review evidence must be a list")
        agent = artifact.get("agent")
        if isinstance(agent, dict) and "session_id" in agent:
            worker_session = _nonempty_text(agent["session_id"], "artifact agent session_id")
            if worker_session == session_id:
                raise StateError("Worker and reviewer session IDs must differ")
        _learned_prefetch_audit(result)
        _json_bytes(result)
        return result

    def _validate_state(
        self,
        state: dict[str, Any],
        expected_run_id: str,
        *,
        allow_legacy_status_scope: bool = False,
    ) -> None:
        required = {
            "schema_version",
            "run_id",
            "revision",
            "issue",
            "issue_sha256",
            "stages",
            "checks",
            "reviews",
            "evidence",
        }
        version = state.get("schema_version")
        if type(version) is not int or version not in {
            _SCHEMA_VERSION,
            _SELF_HOST_SCHEMA_VERSION,
        }:
            raise StateError("Unsupported run state schema version")
        if version == _SELF_HOST_SCHEMA_VERSION:
            required.add("self_host_scope")
        if "snapshot_preflight" in state:
            required.add("snapshot_preflight")
            preflight = state["snapshot_preflight"]
            if (
                not isinstance(preflight, dict)
                or set(preflight) != {"failure_class", "snapshot_capacity"}
                or preflight.get("failure_class") != "snapshot_capacity_exceeded"
                or snapshot_capacity_record(preflight.get("snapshot_capacity")) is None
            ):
                raise StateError("Snapshot preflight record is invalid")
        if "recovery" in state:
            required.add("recovery")
        if "codekb_reference" in state:
            required.add("codekb_reference")
            if not codekb_draft.valid_reference_record(state["codekb_reference"]):
                raise StateError("CodeKB reference record is invalid")
        if "workspace" in state:
            required.add("workspace")
            if state["workspace"] != {"version": _WORKSPACE_RECORD_VERSION} or version != _SCHEMA_VERSION:
                raise StateError("Workspace run record is invalid")
        if "review_advisories" in state:
            required.add("review_advisories")
            if (
                state["review_advisories"] != {"version": _REVIEW_ADVISORIES_RECORD_VERSION}
                or version != _SCHEMA_VERSION
            ):
                raise StateError("Review advisories run record is invalid")
        if "clarification" in state:
            required.add("clarification")
            self._validate_clarification_state(state, expected_run_id)
        if "risk_approvals" in state:
            required.add("risk_approvals")
        if "expectation_approval" in state:
            required.add("expectation_approval")
            try:
                expectations.validate_approval(state)
            except expectations.ExpectationError as exc:
                raise StateError(str(exc)) from exc
        approval_keys = {"approval_requirements", "operator_approvals"}
        present_approval_keys = approval_keys.intersection(state)
        if present_approval_keys and present_approval_keys != approval_keys:
            raise StateError("Operator approval state is incomplete")
        if present_approval_keys:
            required.update(approval_keys)
        if set(state) != required:
            raise StateError("Run state schema is invalid")
        if present_approval_keys:
            requirements = state["approval_requirements"]
            approvals = state["operator_approvals"]
            if (
                not isinstance(requirements, list)
                or len(requirements) > len(STAGES)
                or any(not isinstance(item, str) or item not in STAGES for item in requirements)
                or requirements != sorted(set(requirements), key=STAGES.index)
                or not isinstance(approvals, dict)
                or not set(approvals).issubset(requirements)
            ):
                raise StateError("Operator approval requirements are invalid")
            for stage, approval in approvals.items():
                if (
                    not isinstance(approval, dict)
                    or set(approval) != {
                        "stage", "artifact_sha256", "review_sha256", "prerequisites", "approved_at_ms"
                    }
                    or approval.get("stage") != stage
                    or not isinstance(approval.get("prerequisites"), dict)
                ):
                    raise StateError("Operator approval record is invalid")
                self._validate_digest(approval.get("artifact_sha256"), stage)
                self._validate_digest(approval.get("review_sha256"), stage)
                self._validate_attempt_time(approval.get("approved_at_ms"), stage)
                prereq = approval["prerequisites"]
                if list(prereq) != list(STAGES[: STAGES.index(stage)]):
                    raise StateError("Operator approval prerequisite chain is invalid")
                for digest in prereq.values():
                    self._validate_digest(digest, stage)
        if "risk_approvals" in state:
            risk_approvals = state["risk_approvals"]
            if (
                not isinstance(risk_approvals, dict)
                or not set(risk_approvals).issubset({"implement"})
            ):
                raise StateError("Change-risk approval state is invalid")
            for stage, approval in risk_approvals.items():
                if (
                    not isinstance(approval, dict)
                    or set(approval) != {
                        "stage",
                        "artifact_sha256",
                        "review_sha256",
                        "prerequisites",
                        "change_risk_sha256",
                        "rollback_plan_sha256",
                        "approved_at_ms",
                    }
                    or stage != "implement"
                    or approval.get("stage") != stage
                    or not isinstance(approval.get("prerequisites"), dict)
                ):
                    raise StateError("Change-risk approval record is invalid")
                for field in (
                    "artifact_sha256",
                    "review_sha256",
                    "change_risk_sha256",
                    "rollback_plan_sha256",
                ):
                    self._validate_digest(approval.get(field), stage)
                self._validate_attempt_time(approval.get("approved_at_ms"), stage)
                prereq = approval["prerequisites"]
                if list(prereq) != list(STAGES[: STAGES.index(stage)]):
                    raise StateError("Change-risk approval prerequisite chain is invalid")
                for digest in prereq.values():
                    self._validate_digest(digest, stage)
        if "recovery" in state:
            recovery = _recovery_record(state["recovery"])
            if recovery != state["recovery"] or recovery["from_run"] == expected_run_id:
                raise StateError("Recovery provenance is not normalized or is self-referential")
        if state["run_id"] != expected_run_id:
            raise StateError("Run state ID does not match its directory")
        _revision(state["revision"])
        if version == _SELF_HOST_SCHEMA_VERSION:
            try:
                scope = _self_host.validate_record(state["self_host_scope"])
            except _self_host.SelfHostError as exc:
                if not allow_legacy_status_scope:
                    raise StateError(str(exc)) from exc
                try:
                    scope = _self_host.validate_legacy_record_for_status(
                        state["self_host_scope"]
                    )
                except _self_host.SelfHostError as legacy_exc:
                    raise StateError(str(legacy_exc)) from legacy_exc
            if scope != state["self_host_scope"]:
                raise StateError("Self-host scope is not normalized")
            if scope["base_revision"] != state["revision"]:
                raise StateError("Self-host scope base does not match the run revision")
        issue = state["issue"]
        if issue is None:
            if state["issue_sha256"] is not None:
                raise StateError("Unbound issue has an unexpected digest")
        else:
            normalized_issue = _issue_record(issue)
            if normalized_issue != issue:
                raise StateError("Issue binding is not normalized")
            if state["issue_sha256"] != _digest(issue):
                raise StateError("Issue binding digest is invalid")
            if version == _SELF_HOST_SCHEMA_VERSION:
                try:
                    approved_issue_ref = _self_host.issue_reference(issue)
                    approved_issue_sha256 = _self_host.issue_digest(
                        issue, state["revision"]
                    )
                except _self_host.SelfHostError as exc:
                    raise StateError(str(exc)) from exc
                if (
                    approved_issue_ref != scope["issue"]
                    or approved_issue_sha256 != scope["issue_sha256"]
                ):
                    raise StateError("Bound issue content differs from the self-host grant")

        stages = state["stages"]
        if not isinstance(stages, dict) or set(stages) != set(STAGES):
            raise StateError("Stage state schema or order is invalid")
        if not isinstance(state["checks"], dict) or not isinstance(state["reviews"], dict):
            raise StateError("Run checks and reviews must be objects")
        if not isinstance(state["evidence"], list):
            raise StateError("Run evidence must be a list")
        if set(state["checks"]) != set(state["reviews"]):
            raise StateError("Saved checks and reviews do not match")
        if not set(state["checks"]).issubset(STAGES):
            raise StateError("Saved review refers to an unknown stage")

        for index, stage in enumerate(STAGES):
            record = stages[stage]
            if not isinstance(record, dict):
                raise StateError(f"Invalid state for stage {stage}")
            status = record.get("status")
            attempts = record.get("attempts")
            history = record.get("history")
            if not isinstance(status, str) or status not in {
                "pending",
                "passed",
                "failed",
                "blocked",
                "interrupted",
                "running",
            }:
                raise StateError(f"Invalid status for stage {stage}")
            if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 0:
                raise StateError(f"Invalid attempt count for stage {stage}")
            if not isinstance(history, list) or len(history) != attempts:
                raise StateError(f"Invalid attempt history for stage {stage}")
            for number, entry in enumerate(history, start=1):
                if (
                    not isinstance(entry, dict)
                    or not isinstance(entry.get("attempt"), int)
                    or isinstance(entry.get("attempt"), bool)
                    or entry.get("attempt") != number
                    or not isinstance(entry.get("status"), str)
                    or entry.get("status") not in {
                        "passed",
                        "failed",
                        "blocked",
                        "interrupted",
                        "running",
                    }
                ):
                    raise StateError(f"Invalid attempt history for stage {stage}")
                if entry["status"] in {"failed", "blocked", "interrupted"}:
                    self._validate_cause(entry.get("cause"), stage)
                if entry["status"] in {"passed", "blocked"}:
                    self._validate_digest(entry.get("artifact_sha256"), stage)
                    self._validate_digest(entry.get("review_sha256"), stage)
                    if "artifact_stable_sha256" in entry:
                        self._validate_digest(entry.get("artifact_stable_sha256"), stage)
                    if not isinstance(entry.get("prerequisites"), dict):
                        raise StateError(f"Invalid prerequisite history for stage {stage}")
                has_review_history = _validate_review_history(entry, stage)
                if entry["status"] == "failed" and has_review_history:
                    raise StateError(f"Failed attempt unexpectedly has a review for stage {stage}")
                if entry["status"] == "running":
                    if number != len(history):
                        raise StateError(f"Only the latest attempt may be running for stage {stage}")
                    self._validate_attempt_time(entry.get("started_at_ms"), stage)
                    self._validate_digest(entry.get("token_sha256"), stage)
                    if not isinstance(entry.get("prerequisites"), dict):
                        raise StateError(f"Running attempt prerequisites are invalid for stage {stage}")
                for digest_key in ("candidate_artifact_sha256", "candidate_stable_sha256"):
                    if digest_key in entry:
                        self._validate_digest(entry[digest_key], stage)
                if entry["status"] in {"failed", "blocked", "passed", "interrupted"} and (
                    "started_at_ms" in entry or "finished_at_ms" in entry
                ):
                    self._validate_attempt_time(entry.get("started_at_ms"), stage)
                    self._validate_attempt_time(entry.get("finished_at_ms"), stage)
                    if entry["finished_at_ms"] < entry["started_at_ms"]:
                        raise StateError(f"Attempt times are inconsistent for stage {stage}")
                if entry["status"] in {"blocked", "passed"} and "started_at_ms" in entry:
                    if "artifact_stable_sha256" not in entry:
                        raise StateError(f"Stable artifact digest is missing for stage {stage}")
                if ("candidate_artifact_sha256" in entry) != ("candidate_stable_sha256" in entry):
                    raise StateError(f"Candidate artifact digests are incomplete for stage {stage}")
                if "graph_recheck_pending" in entry:
                    if stage != "graph":
                        raise StateError("Graph recheck checkpoint is attached to a non-graph stage")
                    candidate_digest = (
                        entry.get("artifact_sha256")
                        if entry["status"] in {"passed", "blocked"}
                        else entry.get("candidate_artifact_sha256")
                    )
                    normalized_checkpoint = _graph_recheck_pending_record(
                        entry["graph_recheck_pending"],
                        run_id=expected_run_id,
                        attempt=number,
                        candidate_digest=candidate_digest,
                    )
                    if normalized_checkpoint != entry["graph_recheck_pending"]:
                        raise StateError("Graph recheck checkpoint is not normalized")
                    if entry["status"] in {"passed", "blocked"} and "graph_recheck" not in entry:
                        raise StateError("Resolved graph checkpoint is missing its audit")
                    if entry["status"] not in {
                        "running", "failed", "interrupted", "passed", "blocked"
                    }:
                        raise StateError("Graph recheck checkpoint has an invalid attempt status")
                if "graph_recheck" in entry:
                    if stage != "graph" or entry["status"] not in {"passed", "blocked"}:
                        raise StateError("Graph recheck audit is attached to an invalid attempt")
                    normalized_audit = _graph_recheck_audit_record(entry["graph_recheck"])
                    if normalized_audit != entry["graph_recheck"]:
                        raise StateError("Graph recheck audit is not normalized")
                if entry["status"] == "interrupted" and entry.get("cause_code") not in {
                    "orphaned_process",
                    "keyboard_interrupt",
                    "system_exit",
                }:
                    raise StateError(f"Invalid interruption reason for stage {stage}")
                if "failure_class" in entry and (
                    entry["status"] != "failed"
                    or not isinstance(entry["failure_class"], str)
                    or entry["failure_class"] not in FAILURE_CLASS_CODES
                ):
                    raise StateError(f"Invalid failure classification for stage {stage}")
                if "snapshot_capacity" in entry and (
                    stage != "preview" or entry["status"] != "failed"
                    or entry.get("failure_class") != "snapshot_capacity_exceeded"
                    or snapshot_capacity_record(entry["snapshot_capacity"]) is None
                ):
                    raise StateError(f"Invalid snapshot capacity record for stage {stage}")
                if entry.get("failure_class") == "snapshot_capacity_exceeded" and (
                    stage != "preview" or "snapshot_capacity" not in entry
                ):
                    raise StateError(f"Missing snapshot capacity record for stage {stage}")
                if entry.get("failure_class") == "issue_scope_incomplete" or "scope_diagnostic" in entry:
                    diagnostic = entry.get("scope_diagnostic")
                    if (
                        entry["status"] != "failed"
                        or stage not in {"requirements", "implement"}
                        or entry.get("failure_class") != "issue_scope_incomplete"
                        or diagnostic is None
                        or bounded_scope_diagnostic(diagnostic) != diagnostic
                    ):
                        raise StateError(f"Invalid scope diagnostic for stage {stage}")
                if "reference_ids" in entry:
                    references = entry["reference_ids"]
                    if (
                        entry["status"] != "failed"
                        or entry.get("failure_class") not in DETERMINISTIC_REFUSAL_CODES
                        or not isinstance(references, list)
                        or not references
                        or len(references) > MAX_FAILURE_REFERENCE_IDS
                        or _bounded_failure_reference_ids(references) != references
                    ):
                        raise StateError(f"Invalid deterministic refusal references for stage {stage}")
                status = entry["status"]
                if status == "failed" and "started_at_ms" not in entry:
                    allowed_history_keys = (
                        {"attempt", "status", "cause", "failure_class"}
                        if "failure_class" in entry
                        else {"attempt", "status", "cause"}
                    )
                elif status == "running":
                    allowed_history_keys = {
                        "attempt", "status", "started_at_ms", "token_sha256", "prerequisites"
                    }
                elif status == "interrupted":
                    allowed_history_keys = {
                        "attempt", "status", "started_at_ms", "finished_at_ms", "cause_code",
                        "cause", "prerequisites"
                    }
                elif status == "failed":
                    allowed_history_keys = {
                        "attempt", "status", "started_at_ms", "finished_at_ms", "prerequisites",
                        "cause", "failure_class"
                    }
                elif status in {"blocked", "passed"} and "started_at_ms" not in entry:
                    allowed_history_keys = (
                        {
                            "attempt", "status", "cause", "artifact_sha256", "review_sha256",
                            "prerequisites"
                        }
                        if status == "blocked"
                        else {
                            "attempt", "status", "artifact_sha256", "review_sha256", "prerequisites"
                        }
                    )
                elif status == "blocked":
                    allowed_history_keys = {
                        "attempt", "status", "started_at_ms", "finished_at_ms", "cause",
                        "artifact_sha256", "review_sha256", "prerequisites"
                    }
                else:
                    allowed_history_keys = {
                        "attempt", "status", "started_at_ms", "finished_at_ms",
                        "artifact_sha256", "review_sha256", "prerequisites"
                    }
                if "reference_ids" in entry:
                    allowed_history_keys.add("reference_ids")
                if "snapshot_capacity" in entry:
                    allowed_history_keys.add("snapshot_capacity")
                if "scope_diagnostic" in entry:
                    allowed_history_keys.add("scope_diagnostic")
                if "edit_refusal" in entry:
                    refusal = entry["edit_refusal"]
                    if (
                        stage != "implement" or not isinstance(refusal, dict)
                        or _bound_edit_refusal(state, entry, refusal) != refusal
                    ):
                        raise StateError("Invalid implementation edit refusal")
                    allowed_history_keys.add("edit_refusal")
                if "lease_renewal_failures" in entry:
                    failures = entry["lease_renewal_failures"]
                    if type(failures) is not int or not 1 <= failures <= _MAX_RENEWAL_FAILURES:
                        raise StateError(f"Invalid lease renewal record for stage {stage}")
                    allowed_history_keys.add("lease_renewal_failures")
                for key in ("candidate_artifact_sha256", "candidate_stable_sha256"):
                    if key in entry:
                        allowed_history_keys.add(key)
                if "candidate_edit_sha256" in entry:
                    if stage != "implement":
                        raise StateError(f"Unexpected edit digest for stage {stage}")
                    self._validate_digest(entry["candidate_edit_sha256"], stage)
                    allowed_history_keys.add("candidate_edit_sha256")
                if "artifact_stable_sha256" in entry:
                    allowed_history_keys.add("artifact_stable_sha256")
                if "graph_recheck_pending" in entry:
                    allowed_history_keys.add("graph_recheck_pending")
                if "graph_recheck" in entry:
                    allowed_history_keys.add("graph_recheck")
                if has_review_history:
                    allowed_history_keys.update(_REVIEW_HISTORY_FIELDS)
                    allowed_history_keys.update(
                        _REVIEW_HISTORY_EXTENDED_FIELDS.intersection(entry)
                    )
                if _REQUIREMENT_REPAIR_HISTORY_FIELD in entry:
                    allowed_history_keys.add(_REQUIREMENT_REPAIR_HISTORY_FIELD)
                if "codekb_use" in entry:
                    if not codekb_draft.valid_stage_use(
                        entry["codekb_use"], stage, state.get("codekb_reference")
                    ):
                        raise StateError(f"Invalid CodeKB use record for stage {stage}")
                    allowed_history_keys.add("codekb_use")
                if "codekb_paused_uses" in entry:
                    if not codekb_draft.valid_paused_uses(
                        entry["codekb_paused_uses"], stage, state.get("codekb_reference")
                    ):
                        raise StateError(f"Invalid paused CodeKB use record for stage {stage}")
                    allowed_history_keys.add("codekb_paused_uses")
                if "prior_block" in entry:
                    self._validate_prior_block(state, stage, number, entry["prior_block"])
                    allowed_history_keys.add("prior_block")
                if "regeneration" in entry:
                    self._validate_regeneration(state, stage, number, entry, entry["regeneration"])
                    allowed_history_keys.add("regeneration")
                if "cause_code" in entry and status != "interrupted":
                    raise StateError(f"Unexpected interruption reason for stage {stage}")
                if "regeneration" in entry:
                    self._validate_regeneration(state, stage, number, entry, entry["regeneration"])
                    allowed_history_keys.add("regeneration")
                if "runtime" in entry:
                    self._validate_runtime_history(entry["runtime"], stage)
                    allowed_history_keys.add("runtime")
                if "workspace" in entry:
                    if (
                        stage != "implement" or "workspace" not in state
                        or not workspace_record_valid(entry["workspace"])
                    ):
                        raise StateError(f"Invalid workspace record for stage {stage}")
                    allowed_history_keys.add("workspace")
                if "spec_mapping_projection" in entry:
                    if stage != "spec" or status != "blocked":
                        raise StateError(
                            "Specification mapping projection is only valid on a blocked spec attempt"
                        )
                    requirements_artifact = (
                        stages["requirements"].get("artifact")
                        if isinstance(stages.get("requirements"), dict)
                        else None
                    )
                    _validate_blocked_spec_mapping_projection(
                        entry, entry["spec_mapping_projection"], requirements_artifact
                    )
                    allowed_history_keys.add("spec_mapping_projection")
                if "spec_repair_findings" in entry or "spec_repair_binding" in entry:
                    if stage != "spec" or status != "blocked":
                        raise StateError(
                            "Specification repair context is only valid on a blocked spec attempt"
                        )
                    spec_repair_context(entry)
                    allowed_history_keys.update(
                        {"spec_repair_findings", "spec_repair_binding"}
                    )
                if set(entry) != allowed_history_keys:
                    raise StateError(f"Invalid attempt history schema for stage {stage}")
            if status == "pending":
                if attempts != 0 or record.keys() != {"status", "attempts", "history"}:
                    raise StateError(f"Invalid pending state for stage {stage}")
            elif not attempts or history[-1]["status"] != status:
                raise StateError(f"Invalid latest attempt for stage {stage}")
            if status == "running":
                if set(record) != {"status", "attempts", "history", "active_lease"}:
                    raise StateError(f"Invalid running state schema for stage {stage}")
                lease = record.get("active_lease")
                if (
                    not isinstance(lease, dict)
                    or set(lease) != {
                        "token", "token_sha256", "owner_pid", "started_at_ms", "expires_at_ms"
                    }
                    or not isinstance(lease.get("token"), str)
                    or not re.fullmatch(r"[0-9a-f]{32}", lease["token"])
                    or lease.get("token_sha256")
                    != hashlib.sha256(lease["token"].encode("ascii")).hexdigest()
                    or type(lease.get("owner_pid")) is not int
                    or lease["owner_pid"] < 1
                    or lease.get("token_sha256") != history[-1].get("token_sha256")
                ):
                    raise StateError(f"Invalid active lease for stage {stage}")
                self._validate_attempt_time(lease.get("started_at_ms"), stage)
                self._validate_attempt_time(lease.get("expires_at_ms"), stage)
                if lease["started_at_ms"] != history[-1].get("started_at_ms"):
                    raise StateError(f"Active lease start time differs for stage {stage}")
            if status == "passed":
                passed_keys = {
                    "status",
                    "attempts",
                    "history",
                    "artifact",
                    "artifact_sha256",
                    "review_sha256",
                    "prerequisites",
                }
                if set(record) != passed_keys:
                    raise StateError(f"Invalid passed state schema for stage {stage}")
                self._verify_passed_stage(state, stage, index, enforce_approval=False)
            elif status in {"failed", "blocked", "interrupted"}:
                if set(record) != {"status", "attempts", "history", "cause"}:
                    raise StateError(f"Invalid failed state schema for stage {stage}")
                self._validate_cause(record.get("cause"), stage)
                if record["cause"] != history[-1].get("cause"):
                    raise StateError(f"Latest failure cause is inconsistent for stage {stage}")
            if status == "blocked" or status == "passed":
                if stage not in state["reviews"]:
                    raise StateError(f"Stage {stage} is missing its review")
                review = self._review(state["reviews"][stage], {})
                expected_verdict = "BLOCK" if status == "blocked" else "PASS"
                if review["verdict"] != expected_verdict:
                    raise StateError(f"Unexpected review for stage {stage}")
                if state["checks"][stage] != review.get("checks", []):
                    raise StateError(f"Saved checks are inconsistent for stage {stage}")
                if _digest(review) != history[-1]["review_sha256"]:
                    raise StateError(f"Latest review digest is inconsistent for stage {stage}")
                if review.get("graph_recheck") != history[-1].get("graph_recheck"):
                    raise StateError("Graph recheck audit differs between review and attempt history")
                if "graph_recheck" in review:
                    checkpoint = _graph_recheck_pending_record(
                        history[-1].get("graph_recheck_pending"),
                        run_id=expected_run_id,
                        attempt=history[-1]["attempt"],
                        candidate_digest=history[-1].get("artifact_sha256"),
                    )
                    registry = _feedback_registry_record(
                        review.get("feedback_registry"), "graph"
                    )
                    if _digest(registry) != checkpoint["registry_sha256"]:
                        raise StateError("Final graph recheck uses a different feedback registry")
                prefetch_audit = _learned_prefetch_audit(review)
                if prefetch_audit is not None:
                    if (
                        stage != "analyze"
                        or prefetch_audit["run_id"] != state["run_id"]
                        or prefetch_audit["attempt"] != history[-1]["attempt"]
                        or prefetch_audit["pinned_revision"] != state["revision"]
                    ):
                        raise StateError("Learned prefetch audit is not bound to this attempt")
                    analysis = record.get("artifact")
                    metadata = {
                        item.get("path"): item
                        for item in analysis.get("files", [])
                        if isinstance(item, dict)
                    } if isinstance(analysis, dict) and isinstance(analysis.get("files"), list) else None
                    artifact_digest = history[-1].get("artifact_sha256")
                    audit_sources = [
                        prefetch_audit["original_evidence"],
                        *prefetch_audit["omitted_metadata_evidence"],
                    ]
                    for source in audit_sources:
                        pinned = metadata.get(source["path"]) if metadata is not None else None
                        if (
                            (metadata is not None and (
                                not isinstance(pinned, dict)
                                or any(pinned.get(key) != source[key] for key in ("path", "blob", "size"))
                            ))
                            or not isinstance(artifact_digest, str)
                            or not _SHA256_RE.fullmatch(artifact_digest)
                            or source["id"]
                            != "ev-"
                            + _digest(
                                {
                                    "run_id": state["run_id"],
                                    "artifact_sha256": artifact_digest,
                                    "attempt": prefetch_audit["attempt"],
                                    "path": source["path"],
                                    "blob": source["blob"],
                                }
                            )[:56]
                        ):
                            raise StateError("Learned prefetch audit source is not pinned to the artifact")
                    marker = _PREFETCH_AUDIT_PREFIX + _json_text(prefetch_audit, sort_keys=True)
                    matching_evidence = [
                        entry
                        for entry in state["evidence"]
                        if isinstance(entry, dict)
                        and entry.get("stage") == "analyze"
                        and entry.get("attempt") == prefetch_audit["attempt"]
                    ]
                    if (
                        len(matching_evidence) != 1
                        or matching_evidence[0].get("items", []).count(marker) != 1
                    ):
                        raise StateError("Learned prefetch audit is missing from the state evidence chain")
                latest_entry = history[-1]
                if ("spec_repair_findings" in review) != (
                    "spec_repair_findings" in latest_entry
                ):
                    raise StateError(
                        "Specification repair finding is inconsistent between review and history"
                    )
                if (_REQUIREMENT_REPAIR_HISTORY_FIELD in review) != (
                    _REQUIREMENT_REPAIR_HISTORY_FIELD in latest_entry
                ):
                    raise StateError(
                        "Requirement repair finding is inconsistent between review and history"
                    )
                expected_history = _review_attempt_record(
                    review,
                    stage,
                    latest_entry.get("spec_mapping_projection") if stage == "spec" else None,
                )
                if expected_history is not None:
                    inconsistent = False
                    for key, value in expected_history.items():
                        actual = history[-1].get(key)
                        if key == _REQUIREMENT_REPAIR_HISTORY_FIELD:
                            if not isinstance(actual, dict) or any(
                                actual.get(meta_key) != meta_value
                                for meta_key, meta_value in value.items()
                            ):
                                inconsistent = True
                                break
                        elif actual != value:
                            inconsistent = True
                            break
                    if inconsistent:
                        raise StateError(f"Latest review attempt history is inconsistent for stage {stage}")
                elif _REVIEW_HISTORY_FIELDS.intersection(history[-1]):
                    raise StateError(f"Unexpected review attempt history for stage {stage}")
            elif stage in state["reviews"]:
                raise StateError(f"Unexpected review for stage {stage}")
        _graph_recheck_history_pending(state)
        for entry in state["evidence"]:
            if not isinstance(entry, dict) or entry.get("stage") not in STAGES:
                raise StateError("Invalid run evidence record")
            if (
                not isinstance(entry.get("attempt"), int)
                or isinstance(entry.get("attempt"), bool)
                or entry["attempt"] < 1
            ):
                raise StateError("Invalid run evidence attempt")
            _nonempty_text(entry.get("session_id"), "evidence session_id")
            items = entry.get("items")
            if not isinstance(items, list) or not items:
                raise StateError("Run evidence items must be nonempty")
            for item in items:
                _nonempty_text(item, "evidence item")

    def _prerequisite_digests(self, state: dict[str, Any], index: int) -> dict[str, str]:
        prerequisites: dict[str, str] = {}
        for prior_stage in STAGES[:index]:
            self._verify_passed_stage(state, prior_stage)
            prerequisites[prior_stage] = state["stages"][prior_stage]["artifact_sha256"]
        return prerequisites

    def _verify_passed_stage(
        self,
        state: dict[str, Any],
        stage: str,
        index: int | None = None,
        *,
        enforce_approval: bool = True,
    ) -> None:
        if stage not in STAGES:
            raise StateError(f"Unknown stage: {stage!r}")
        if index is None:
            index = STAGES.index(stage)
        record = state["stages"][stage]
        if record.get("status") != "passed":
            raise StateError(f"Stage {stage} has not passed review")
        artifact = record.get("artifact")
        review = state["reviews"].get(stage)
        if not isinstance(artifact, dict) or not isinstance(review, dict):
            raise StateError(f"Stage {stage} is missing its artifact or review")
        if record.get("artifact_sha256") != _digest(artifact):
            raise StateError(f"Artifact digest is invalid for stage {stage}")
        if record.get("review_sha256") != _digest(review):
            raise StateError(f"Review digest is invalid for stage {stage}")
        verified_review = self._review(review, artifact)
        if verified_review["verdict"] != "PASS":
            raise StateError(f"Stage {stage} does not have a passing review")
        if state["checks"].get(stage) != verified_review.get("checks", []):
            raise StateError(f"Saved checks are inconsistent for stage {stage}")
        if index >= STAGES.index("requirements") and state["issue"] is None:
            raise StateError("An issue must be bound before requirements")
        expected: dict[str, str] = {}
        for prior_stage in STAGES[:index]:
            prior = state["stages"][prior_stage]
            if prior.get("status") != "passed":
                raise StateError(f"Stage {prior_stage} must pass before {stage}")
            self._verify_passed_stage(
                state, prior_stage, enforce_approval=enforce_approval
            )
            expected[prior_stage] = prior.get("artifact_sha256")
        if record.get("prerequisites") != expected:
            raise StateError(f"Prerequisite digests are invalid for stage {stage}")
        latest = record["history"][-1]
        if (
            latest.get("artifact_sha256") != record["artifact_sha256"]
            or latest.get("review_sha256") != record["review_sha256"]
            or latest.get("prerequisites") != expected
        ):
            raise StateError(f"Passed attempt history is inconsistent for stage {stage}")
        if latest.get("artifact_stable_sha256") is not None and latest.get(
            "artifact_stable_sha256"
        ) not in _accepted_stable_digests(artifact):
            raise StateError(f"Stable artifact digest is invalid for stage {stage}")
        if enforce_approval:
            approval_status = self.operator_approval_status(state, stage)
            if approval_status != "not_required" and approval_status != "approved":
                raise StateError(
                    f"Stage {stage} requires current operator approval ({approval_status})"
                )
            if stage == "implement":
                risk_status = self.risk_approval_status(state)
                if risk_status not in {"not_required", "approved"}:
                    raise StateError(
                        f"Stage implement requires current change-risk approval ({risk_status})"
                    )

    @staticmethod
    def _validate_digest(value: Any, stage: str) -> None:
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
            raise StateError(f"Invalid digest for stage {stage}")

    @staticmethod
    def _validate_cause(value: Any, stage: str) -> None:
        if (
            not isinstance(value, dict)
            or set(value) != {"type", "message"}
            or not isinstance(value["type"], str)
            or not value["type"].strip()
            or not isinstance(value["message"], str)
            or not value["message"].strip()
        ):
            raise StateError(f"Invalid failure cause for stage {stage}")

    @staticmethod
    def _validate_attempt_time(value: Any, stage: str) -> None:
        if type(value) is not int or not 1_500_000_000_000 <= value <= 9_999_999_999_999:
            raise StateError(f"Invalid attempt timestamp for stage {stage}")

    def _validate_prior_block(
        self,
        state: dict[str, Any],
        stage: str,
        attempt: int,
        value: Any,
    ) -> None:
        expected_keys = {
            "attempt",
            "review_sha256",
            "reason_code",
            "feedback_ids",
            "failed_check_ids",
            "feedback_status",
            "feedback_evidence",
        }
        if not isinstance(value, dict) or set(value) != expected_keys:
            raise StateError(f"Invalid preserved BLOCK evidence for stage {stage}")
        source_attempt = value.get("attempt")
        if (
            type(source_attempt) is not int
            or source_attempt < 1
            or source_attempt >= attempt
        ):
            raise StateError(f"Preserved BLOCK attempt is invalid for stage {stage}")
        self._validate_digest(value.get("review_sha256"), stage)
        reason = value.get("reason_code")
        if not isinstance(reason, str) or reason not in _REVIEW_HISTORY_REASON_CODES:
            raise StateError(f"Preserved BLOCK reason is invalid for stage {stage}")
        feedback = _bounded_check_ids(value.get("feedback_ids"), "preserved feedback IDs")
        failed = _bounded_check_ids(value.get("failed_check_ids"), "preserved failed check IDs")
        evidence = value.get("feedback_evidence")
        if not isinstance(evidence, list) or len(evidence) > _MAX_REVIEW_IDS:
            raise StateError(f"Preserved BLOCK provenance is invalid for stage {stage}")
        normalized_evidence: list[dict[str, str]] = []
        for item in evidence:
            if (
                not isinstance(item, dict)
                or set(item) != {"id", "provenance"}
                or not isinstance(item.get("id"), str)
                or not _REVIEW_CHECK_ID_RE.fullmatch(item["id"])
                or not isinstance(item.get("provenance"), str)
                or item["provenance"] not in _FEEDBACK_PROVENANCE_CODES
                or item["id"] not in feedback
            ):
                raise StateError(f"Preserved BLOCK provenance is invalid for stage {stage}")
            normalized_evidence.append({"id": item["id"], "provenance": item["provenance"]})
        if len({item["id"] for item in normalized_evidence}) != len(normalized_evidence):
            raise StateError(f"Preserved BLOCK provenance contains duplicates for stage {stage}")
        status = value.get("feedback_status")
        expected_status = "identified" if feedback else "unidentified"
        if status != expected_status:
            raise StateError(f"Preserved BLOCK feedback status is invalid for stage {stage}")
        source_history = state["stages"][stage]["history"]
        source = source_history[source_attempt - 1]
        source_feedback = source.get("feedback_ids", [])
        source_failed = source.get("failed_check_ids", [])
        if (
            source.get("status") != "blocked"
            or source.get("review_sha256") != value.get("review_sha256")
            or ("reason_code" in source and source.get("reason_code") != reason)
            or not isinstance(source_feedback, list)
            or not isinstance(source_failed, list)
        ):
            raise StateError(f"Preserved BLOCK evidence is not bound to its source attempt for stage {stage}")
        if source.get("reviewer_verdict") == "PASS":
            expected_feedback = list(source_failed)
        elif source.get("reviewer_verdict") == "BLOCK":
            expected_feedback = list(source_feedback)
        else:
            expected_feedback = feedback
        if feedback != expected_feedback or failed != source_failed:
            raise StateError(f"Preserved BLOCK IDs differ from their source attempt for stage {stage}")
        source_registry = source.get("feedback_registry")
        if isinstance(source_registry, list):
            expected_evidence = self._feedback_evidence(source_registry, feedback)
            if normalized_evidence != expected_evidence:
                raise StateError(f"Preserved BLOCK provenance differs from its source attempt for stage {stage}")
        elif normalized_evidence:
            raise StateError(f"Legacy BLOCK evidence cannot add provenance for stage {stage}")

    def _validate_regeneration(
        self,
        state: dict[str, Any],
        stage: str,
        attempt: int,
        current: dict[str, Any],
        value: Any,
    ) -> None:
        expected_keys = {
            "prior_block_attempt",
            "prior_review_sha256",
            "prior_artifact_sha256",
            "prior_artifact_stable_sha256",
            "artifact_sha256",
            "artifact_stable_sha256",
            "reason_code",
        }
        if not isinstance(value, dict) or set(value) != expected_keys:
            raise StateError(f"Invalid artifact regeneration record for stage {stage}")
        source_attempt = value.get("prior_block_attempt")
        if type(source_attempt) is not int or source_attempt < 1 or source_attempt >= attempt:
            raise StateError(f"Invalid prior BLOCK attempt for stage {stage}")
        prior = state["stages"][stage]["history"][source_attempt - 1]
        if (
            prior.get("status") != "blocked"
            or prior.get("review_sha256") != value.get("prior_review_sha256")
            or prior.get("artifact_sha256") != value.get("prior_artifact_sha256")
            or prior.get("artifact_stable_sha256")
            != value.get("prior_artifact_stable_sha256")
        ):
            raise StateError(f"Artifact regeneration is not bound to its prior BLOCK for stage {stage}")
        self._validate_digest(value.get("prior_review_sha256"), stage)
        self._validate_digest(value.get("prior_artifact_sha256"), stage)
        prior_stable = value.get("prior_artifact_stable_sha256")
        if prior_stable is not None:
            self._validate_digest(prior_stable, stage)
        self._validate_digest(value.get("artifact_sha256"), stage)
        self._validate_digest(value.get("artifact_stable_sha256"), stage)
        current_digest = current.get("artifact_sha256", current.get("candidate_artifact_sha256"))
        current_stable = current.get(
            "artifact_stable_sha256", current.get("candidate_stable_sha256")
        )
        if (
            current_digest != value.get("artifact_sha256")
            or current_stable != value.get("artifact_stable_sha256")
            or (prior_stable is not None and prior_stable == current_stable)
            or (prior_stable is None and value.get("prior_artifact_sha256") == current_digest)
            or value.get("reason_code") not in _SAVED_REASON_CODES
        ):
            raise StateError(f"Artifact regeneration identity is invalid for stage {stage}")

    @staticmethod
    def _validate_runtime_history(value: Any, stage: str) -> None:
        try:
            from .runtime_profile import RuntimeProfileError, validate_call_record

            if not isinstance(value, list) or not 1 <= len(value) <= 16:
                raise StateError(f"Runtime history is invalid for stage {stage}")
            normalized = [validate_call_record(item, stage=stage) for item in value]
            if normalized != value:
                raise StateError(f"Runtime history is not normalized for stage {stage}")
        except RuntimeProfileError as exc:
            raise StateError(f"Runtime history is invalid for stage {stage}") from exc

    def _record_failure(
        self, state: dict[str, Any], stage: str, exc: BaseException
    ) -> None:
        failure_class = _stage_failure_class(exc, stage)
        self._record_attempt(
            state,
            stage,
            "failed",
            cause=_cause(exc),
            failure_class=failure_class,
            reference_ids=_failure_reference_ids(exc, failure_class),
            scope_diagnostic=scope_diagnostic_from_error(exc) if failure_class == "issue_scope_incomplete" else None,
            snapshot_capacity=(
                snapshot_capacity_record(getattr(exc, "snapshot_capacity", None))
                if failure_class == "snapshot_capacity_exceeded" else None
            ),
        )

    @staticmethod
    def _record_attempt(
        state: dict[str, Any],
        stage: str,
        status: str,
        *,
        cause: dict[str, str] | None = None,
        artifact: dict[str, Any] | None = None,
        artifact_sha256: str | None = None,
        review_sha256: str | None = None,
        prerequisites: dict[str, str] | None = None,
        failure_class: str | None = None,
        reference_ids: list[str] | None = None,
        scope_diagnostic: dict[str, Any] | None = None,
        snapshot_capacity: dict[str, int] | None = None,
        review_attempt: dict[str, Any] | None = None,
    ) -> None:
        if status == "failed":
            if (
                not isinstance(failure_class, str)
                or failure_class not in FAILURE_CLASS_CODES
            ):
                raise StateError("Failed attempt requires a known failure classification")
        elif failure_class is not None:
            raise StateError("Only failed attempts may carry a failure classification")
        if failure_class == "snapshot_capacity_exceeded" or snapshot_capacity is not None:
            if (
                status != "failed" or stage != "preview"
                or failure_class != "snapshot_capacity_exceeded"
                or snapshot_capacity_record(snapshot_capacity) is None
            ):
                raise StateError("Only preview capacity failures may carry valid capacity evidence")
        if failure_class == "issue_scope_incomplete" or scope_diagnostic is not None:
            if (
                status != "failed"
                or stage not in {"requirements", "implement"}
                or failure_class != "issue_scope_incomplete"
                or scope_diagnostic is None
                or bounded_scope_diagnostic(scope_diagnostic) != scope_diagnostic
            ):
                raise StateError("Only scope failures may carry a valid scope diagnostic")
        if reference_ids is not None:
            if (
                status != "failed"
                or failure_class not in DETERMINISTIC_REFUSAL_CODES
                or not reference_ids
                or len(reference_ids) > MAX_FAILURE_REFERENCE_IDS
                or _bounded_failure_reference_ids(reference_ids) != reference_ids
            ):
                raise StateError("Only deterministic failures may carry bounded reference IDs")
        record = state["stages"][stage]
        attempt = record["attempts"] + 1
        history = list(record["history"])
        entry: dict[str, Any] = {"attempt": attempt, "status": status}
        if cause is not None:
            entry["cause"] = cause
        if failure_class is not None:
            entry["failure_class"] = failure_class
        if reference_ids is not None:
            entry["reference_ids"] = list(reference_ids)
        if scope_diagnostic is not None:
            entry["scope_diagnostic"] = scope_diagnostic
        if snapshot_capacity is not None:
            entry["snapshot_capacity"] = snapshot_capacity
        if artifact_sha256 is not None:
            entry["artifact_sha256"] = artifact_sha256
        if review_sha256 is not None:
            entry["review_sha256"] = review_sha256
        if prerequisites is not None:
            entry["prerequisites"] = prerequisites
        if review_attempt is not None:
            review_fields = set(review_attempt)
            if (
                status not in {"passed", "blocked"}
                or not _REVIEW_HISTORY_FIELDS.issubset(review_fields)
                or review_fields - _REVIEW_HISTORY_FIELDS
                - _REVIEW_HISTORY_EXTENDED_FIELDS
                - {_REQUIREMENT_REPAIR_HISTORY_FIELD}
            ):
                raise StateError("Review attempt metadata cannot be recorded for this status")
            entry.update(_copy_json(review_attempt))
        state["checks"].pop(stage, None)
        state["reviews"].pop(stage, None)
        record.clear()
        record.update({"status": status, "attempts": attempt, "history": history})
        if status == "passed":
            record.update(
                {
                    "artifact": artifact,
                    "artifact_sha256": artifact_sha256,
                    "review_sha256": review_sha256,
                    "prerequisites": prerequisites,
                }
            )
        if cause is not None:
            record["cause"] = cause
        record["history"].append(entry)
