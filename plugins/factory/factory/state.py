"""Durable, fail-closed run state for the factory pipeline."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

from . import self_host as _self_host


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

FAILURE_CLASS_CODES = frozenset(
    {
        "model_timeout",
        "response_contract",
        "edit_rejected",
        "preview_start_failed",
        "unknown_check_id",
        "unknown",
    }
)
DETERMINISTIC_REFUSAL_CODES = frozenset({"edit_rejected", "unknown_check_id"})
MAX_FAILURE_REFERENCE_IDS = 10
_MAX_FAILURE_REFERENCE_BYTES = 1_536
_FAILURE_REFERENCE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,1023}\Z")

_RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_REVISION_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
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
_MAX_REVIEW_IDS = 10
# Current maximum is 133: 100 configured checks, 20 acceptance criteria,
# 3 categories, 2 verification checks, and 8 scoped checks. Keep a bounded
# round-number headroom while preserving every emitted check identifier.
MAX_REVIEW_CHECK_IDS = 256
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
        "other",
        "stage_inapplicable",
    }
)


class StateError(ValueError):
    """Raised when a run state is invalid or a stage gate is not satisfied."""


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


def _copy_json(value: Any) -> Any:
    return json.loads(_json_text(value, sort_keys=False))


def _nonempty_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise StateError(f"{label} must be a nonempty string")
    return value


def _cause(exc: BaseException) -> dict[str, str]:
    message = str(exc).strip() or type(exc).__name__
    return {
        "type": type(exc).__name__,
        "message": message[:_MAX_CAUSE_LENGTH],
    }


def _failure_class(exc: BaseException) -> str:
    """Return only a trusted fixed classification carried by a typed error."""
    value = getattr(type(exc), "factory_failure_class", None)
    return value if isinstance(value, str) and value in FAILURE_CLASS_CODES else "unknown"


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


def _review_attempt_record(review: dict[str, Any]) -> dict[str, Any] | None:
    """Return the bounded independent/deterministic outcome saved for one attempt."""
    present = _REVIEW_METADATA_MARKERS.intersection(review)
    if not present:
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
    return {
        "reviewer_verdict": reviewer_verdict,
        "checks_verdict": checks_verdict,
        "stop_source": stop_source,
        "reason_code": reason_code,
        "feedback_ids": reviewer_feedback_ids,
        "failed_check_ids": failed_check_ids,
        "emitted_check_ids": emitted_check_ids,
    }


def _validate_review_history(entry: dict[str, Any], stage: str) -> bool:
    present = _REVIEW_HISTORY_FIELDS.intersection(entry)
    if not present:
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
    return True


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

    def create(
        self,
        revision: str,
        *,
        self_host: dict[str, Any] | None = None,
        recovery: dict[str, Any] | None = None,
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
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        for _ in range(8):
            run_id = uuid.uuid4().hex
            run_dir = self._path_for(run_id)
            try:
                run_dir.mkdir(mode=0o700)
            except FileExistsError:
                continue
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
            }
            if scope is not None:
                state["self_host_scope"] = scope
            if provenance is not None:
                state["recovery"] = provenance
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

    def load(self, run_id: str) -> dict[str, Any]:
        """Load and validate a run snapshot, including saved stage digests."""
        with closing(self._connect(run_id, read_only=True)) as db:
            state = self._read_state(db, run_id)
        self._validate_state(state, run_id)
        return state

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

    def get_artifact(self, run_id: str, stage: str) -> dict[str, Any]:
        """Return an artifact only after its review and prerequisite chain validate."""
        if stage not in STAGES:
            raise StateError(f"Unknown stage: {stage!r}")
        state = self.load(run_id)
        self._verify_passed_stage(state, stage)
        return _copy_json(state["stages"][stage]["artifact"])

    def run_stage(
        self,
        run_id: str,
        stage: str,
        produce: Callable[[dict[str, Any]], dict[str, Any]],
        review: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
        *,
        self_host: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run one gated stage; same-run workers serialize for the full callback."""
        if stage not in STAGES:
            raise StateError(f"Unknown stage: {stage!r}")
        if not callable(produce) or not callable(review):
            raise StateError("produce and review must be callable")

        index = STAGES.index(stage)
        with closing(self._connect(run_id)) as db:
            # SQLite drops this lock when the process exits, including a hard exit.
            db.execute("BEGIN IMMEDIATE")
            try:
                state = self._read_state(db, run_id)
                self._validate_state(state, run_id)
                self._check_self_host_scope(state, self_host)
                stage_state = state["stages"][stage]

                if stage_state["status"] == "passed":
                    self._verify_passed_stage(state, stage)
                    artifact = _copy_json(stage_state["artifact"])
                    db.commit()
                    return artifact

                try:
                    prerequisites = self._prerequisite_digests(state, index)
                    if index >= STAGES.index("requirements") and state["issue"] is None:
                        raise StateError("An issue must be bound before requirements")
                except StateError as exc:
                    self._record_failure(state, stage, exc)
                    self._write_state(db, state)
                    db.commit()
                    raise

                callback_state = _copy_json(state)
                try:
                    artifact = self._artifact(produce(_copy_json(callback_state)))
                    review_state = self._review(
                        review(_copy_json(artifact), _copy_json(callback_state)),
                        artifact,
                    )
                    review_attempt = _review_attempt_record(review_state)
                except Exception as exc:
                    self._record_failure(state, stage, exc)
                    self._write_state(db, state)
                    db.commit()
                    if isinstance(exc, StateError):
                        raise
                    raise StateError(f"Stage {stage} failed: {_cause(exc)['message']}") from exc

                artifact_digest = _digest(artifact)
                review_digest = _digest(review_state)
                evidence_record = {
                    "stage": stage,
                    "attempt": stage_state["attempts"] + 1,
                    "session_id": review_state["session_id"],
                    "items": list(review_state["evidence"]),
                }
                if review_state["verdict"] == "BLOCK":
                    reason = str(review_state.get("reason", "Review blocked this stage"))
                    blocked = StateError(reason[:_MAX_CAUSE_LENGTH])
                    self._record_attempt(
                        state,
                        stage,
                        "blocked",
                        cause=_cause(blocked),
                        artifact_sha256=artifact_digest,
                        review_sha256=review_digest,
                        prerequisites=prerequisites,
                        review_attempt=review_attempt,
                    )
                    state["checks"][stage] = _copy_json(review_state.get("checks", []))
                    state["reviews"][stage] = review_state
                    state["evidence"].append(evidence_record)
                    self._write_state(db, state)
                    db.commit()
                    raise StateError(f"Stage {stage} blocked by review: {reason}")

                self._record_attempt(
                    state,
                    stage,
                    "passed",
                    artifact=artifact,
                    artifact_sha256=artifact_digest,
                    review_sha256=review_digest,
                    prerequisites=prerequisites,
                    review_attempt=review_attempt,
                )
                state["checks"][stage] = _copy_json(review_state.get("checks", []))
                state["reviews"][stage] = review_state
                state["evidence"].append(evidence_record)
                self._write_state(db, state)
                db.commit()
                return _copy_json(artifact)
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
        if not isinstance(result.get("evidence"), list):
            raise StateError("Review evidence must be a list")
        agent = artifact.get("agent")
        if isinstance(agent, dict) and "session_id" in agent:
            worker_session = _nonempty_text(agent["session_id"], "artifact agent session_id")
            if worker_session == session_id:
                raise StateError("Worker and reviewer session IDs must differ")
        _json_bytes(result)
        return result

    def _validate_state(self, state: dict[str, Any], expected_run_id: str) -> None:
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
        if "recovery" in state:
            required.add("recovery")
        if set(state) != required:
            raise StateError("Run state schema is invalid")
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
                raise StateError(str(exc)) from exc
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
                    or entry.get("status") not in {"passed", "failed", "blocked"}
                ):
                    raise StateError(f"Invalid attempt history for stage {stage}")
                if entry["status"] in {"failed", "blocked"}:
                    self._validate_cause(entry.get("cause"), stage)
                if entry["status"] in {"passed", "blocked"}:
                    self._validate_digest(entry.get("artifact_sha256"), stage)
                    self._validate_digest(entry.get("review_sha256"), stage)
                    if not isinstance(entry.get("prerequisites"), dict):
                        raise StateError(f"Invalid prerequisite history for stage {stage}")
                has_review_history = _validate_review_history(entry, stage)
                if entry["status"] == "failed" and has_review_history:
                    raise StateError(f"Failed attempt unexpectedly has a review for stage {stage}")
                if "failure_class" in entry and (
                    entry["status"] != "failed"
                    or not isinstance(entry["failure_class"], str)
                    or entry["failure_class"] not in FAILURE_CLASS_CODES
                ):
                    raise StateError(f"Invalid failure classification for stage {stage}")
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
                allowed_history_keys = {
                    "failed": {"attempt", "status", "cause", "failure_class"}
                    if "failure_class" in entry
                    else {"attempt", "status", "cause"},
                    "blocked": {
                        "attempt",
                        "status",
                        "cause",
                        "artifact_sha256",
                        "review_sha256",
                        "prerequisites",
                    },
                    "passed": {
                        "attempt",
                        "status",
                        "artifact_sha256",
                        "review_sha256",
                        "prerequisites",
                    },
                }[entry["status"]]
                if "reference_ids" in entry:
                    allowed_history_keys.add("reference_ids")
                if has_review_history:
                    allowed_history_keys.update(_REVIEW_HISTORY_FIELDS)
                if set(entry) != allowed_history_keys:
                    raise StateError(f"Invalid attempt history schema for stage {stage}")
            if status == "pending":
                if attempts != 0 or record.keys() != {"status", "attempts", "history"}:
                    raise StateError(f"Invalid pending state for stage {stage}")
            elif not attempts or history[-1]["status"] != status:
                raise StateError(f"Invalid latest attempt for stage {stage}")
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
                self._verify_passed_stage(state, stage, index)
            elif status in {"failed", "blocked"}:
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
                expected_history = _review_attempt_record(review)
                if expected_history is not None:
                    if any(history[-1].get(key) != value for key, value in expected_history.items()):
                        raise StateError(f"Latest review attempt history is inconsistent for stage {stage}")
                elif _REVIEW_HISTORY_FIELDS.intersection(history[-1]):
                    raise StateError(f"Unexpected review attempt history for stage {stage}")
            elif stage in state["reviews"]:
                raise StateError(f"Unexpected review for stage {stage}")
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
        self, state: dict[str, Any], stage: str, index: int | None = None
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

    def _record_failure(
        self, state: dict[str, Any], stage: str, exc: BaseException
    ) -> None:
        failure_class = _failure_class(exc)
        self._record_attempt(
            state,
            stage,
            "failed",
            cause=_cause(exc),
            failure_class=failure_class,
            reference_ids=_failure_reference_ids(exc, failure_class),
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
        if artifact_sha256 is not None:
            entry["artifact_sha256"] = artifact_sha256
        if review_sha256 is not None:
            entry["review_sha256"] = review_sha256
        if prerequisites is not None:
            entry["prerequisites"] = prerequisites
        if review_attempt is not None:
            if status not in {"passed", "blocked"} or set(review_attempt) != _REVIEW_HISTORY_FIELDS:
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
