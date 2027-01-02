"""Local record of the human operations whose completion Factory observes.

The rows live in their own table beside the run state. They are written after
the operation itself is committed, so a failed write cannot change a gate. The
reader compares them with the evidence the operation left behind and reports an
operation without a row as unmeasured. No gate reads this table.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import uuid
from contextlib import closing
from typing import Any, Callable


SCHEMA_VERSION = 1
CATEGORIES = ("planned_approval", "added_information", "correction", "stop", "take_over")
_TABLE = "human_interventions"
_START_ID = "measurement-start"
_START = '{"from":"run_start","schema_version":1}'
_MAX_ROWS = 1_000
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_HEX32 = re.compile(r"[0-9a-f]{32}\Z")
_QUESTION = re.compile(r"q-[0-9a-f]{24}\Z")
# Written before the question is asked, so that a stop whose record is lost stays visible.
_PENDING = re.compile(r"pending:(run_stop|manual_take_over):[0-9a-f]{64}:[0-9a-f]{32}\Z")
_GATES = ("change_risk", "operator")
# operation: (category, how a person stands behind it, evidence fields)
_JOURNALED: dict[str, tuple[str, str, dict[str, re.Pattern[str] | None]]] = {
    "stage_approval": ("planned_approval", "terminal_confirmed",
                       {"artifact_sha256": _SHA256, "review_sha256": _SHA256, "gates": None}),
    "expectation_approval": ("planned_approval", "terminal_confirmed",
                             {"spec_review_sha256": _SHA256, "plan_sha256": _SHA256}),
    "clarification_answer": ("added_information", "terminal_confirmed", {"question_id": _QUESTION}),
    "issue_hold_release": ("added_information", "terminal_confirmed",
                           {"decision_id": _HEX32, "release_id": _HEX32}),
    "run_stop": ("stop", "terminal_confirmed", {"position_sha256": _SHA256, "history_sha256": _SHA256}),
    "queue_abandon": ("stop", "terminal_confirmed", {"queue_id": _HEX32}),
    "manual_take_over": ("take_over", "terminal_confirmed",
                         {"position_sha256": _SHA256, "history_sha256": _SHA256}),
    # The attempt history keeps a reason only with a candidate, and a question undoes its attempt.
    # The start time tells an undone attempt from the next one with the same number.
    "retry_declared": ("by_reason", "declared_with_retry_reason", {
        "reason_code": re.compile(r"(?:review_feedback_applied|independent_evidence_added|environment_recovered)\Z"),
        "prior_review_sha256": _SHA256, "attempt_started_at_ms": re.compile(r"[0-9]{13}\Z")}),
}
_RETRY_REASONS = {
    "review_feedback_applied": "correction",
    "independent_evidence_added": "added_information",
    "environment_recovered": None,
}
# The stage did not accept the retry: no usable reason, or the blocked artifact came back unchanged.
_REFUSED_RETRIES = frozenset({"retry_reason_required", "blocked_artifact_replay"})
_NOT_OBSERVED = (
    "issue_text_or_comment_selection",
    "work_outside_factory",
    "interrupt_without_a_confirmed_stop",
    "retry_reason_without_a_prior_block",
    # Confirmed by a person, but for the repository and not for one run. Each keeps its own record.
    "codekb_save",
    "domain_knowledge_approval",
    "improvement_candidate_decision",
    # Also for the repository. The created files are the only record.
    "starter_file_creation",
    # The confirmation before publishing. The pull request record of the run is its only record.
    "pull_request_publication",
)


class InterventionError(ValueError):
    def __init__(self, reason_code: str):
        super().__init__(reason_code)
        self.reason_code = reason_code


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8", "strict")).hexdigest()


def current_stage(state: dict[str, Any]) -> str:
    """Return the first stage that has not passed, or the last stage."""
    return next((name for name, record in state["stages"].items() if record["status"] != "passed"), "report")


def _untimed(approval: dict[str, Any]) -> dict[str, Any]:
    """Approving the same content again changes only the time, which is no progress."""
    return {key: value for key, value in approval.items() if key != "approved_at_ms"}


def position_sha256(state: dict[str, Any]) -> str:
    """Identify how far the saved run has come. Any further progress changes it."""
    clarification, expectation = state.get("clarification"), state.get("expectation_approval")
    # Added only when present, so that the position of every other run keeps its ID.
    added = {} if expectation is None else {"expectation_approval": _untimed(expectation)}
    approvals = [{stage: _untimed(value) for stage, value in state[key].items()} if key in state else None
                 for key in ("operator_approvals", "risk_approvals")]
    return digest({
        **added,
        "run_id": state["run_id"],
        "revision": state["revision"],
        "issue_sha256": state["issue_sha256"],
        "stages": [[name, record["status"], digest(record["history"])]
                   for name, record in sorted(state["stages"].items())],
        "approvals": [state.get("approval_requirements"), *approvals],
        "clarification": [clarification.get("status"), clarification["question"]["id"]]
        if isinstance(clarification, dict) else None,
    })


def has_live_lease(state: dict[str, Any]) -> bool:
    return any("active_lease" in record and record["active_lease"]["expires_at_ms"] > time.time() * 1_000
               for record in state["stages"].values())


def create_table(db: sqlite3.Connection, *, from_run_start: bool = False) -> None:
    db.execute(f"CREATE TABLE IF NOT EXISTS {_TABLE} (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
    if from_run_start:
        db.execute(f"INSERT INTO {_TABLE} VALUES (?, ?)", (_START_ID, _START))


def _identifier(run_id: str, operation: str, stage: str, attempt: int | None, evidence: dict[str, Any]) -> str:
    return digest([SCHEMA_VERSION, run_id, operation, stage, attempt, evidence])


def _record(state: dict[str, Any], operation: str, stage: str, evidence: dict[str, Any]) -> dict[str, Any]:
    attempt = state["stages"][stage]["attempts"] or None
    return {
        "schema_version": SCHEMA_VERSION,
        "id": _identifier(state["run_id"], operation, stage, attempt, evidence),
        "run_id": state["run_id"],
        "operation": operation,
        "stage": stage,
        "attempt": attempt,
        "recorded_at_ms": int(time.time() * 1_000),
        "evidence": evidence,
    }


def _save(store: Any, record: dict[str, Any], *, completes: str | None = None) -> bool:
    """Add one row; the same completed operation is stored only once.

    ``completes`` is the ID prefix of the pending rows that this record settles.
    """
    _validate(record, record["run_id"])
    with closing(store._connect(record["run_id"])) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            create_table(db)
            cursor = db.execute(f"INSERT OR IGNORE INTO {_TABLE} VALUES (?, ?)", (record["id"], _json(record)))
            if completes is not None:
                db.execute(f"DELETE FROM {_TABLE} WHERE substr(id, 1, ?)=?", (len(completes), completes))
            return cursor.rowcount == 1


def note(store: Any, state: dict[str, Any], operation: str, evidence: dict[str, Any],
         stage: str | None = None) -> bool:
    """Record an operation that is already committed. A failure stays visible in ``summary``."""
    try:
        _save(store, _record(state, operation, stage or current_stage(state), evidence))
        return True
    except Exception:
        return False


def _latest_block(history: list[dict[str, Any]]) -> str | None:
    return next((entry["review_sha256"] for entry in reversed(history) if entry["status"] == "blocked"), None)


def note_retry(store: Any, state: dict[str, Any], stage: str, reason_code: str) -> None:
    """Record why an operator retries a blocked stage, before the new attempt can fail or be undone."""
    blocked = store._blocked_artifacts(state, stage)
    if not blocked:
        return
    prior = blocked[-1]
    if reason_code == "review_feedback_applied" and not (prior["feedback_ids"] or prior["failed_check_ids"]):
        return  # The stage refuses this reason, because the review named nothing to apply.
    note(store, state, "retry_declared", {
        "reason_code": reason_code, "prior_review_sha256": prior["review_sha256"],
        "attempt_started_at_ms": str(state["stages"][stage]["history"][-1]["started_at_ms"])}, stage)


def _validate(value: Any, run_id: str) -> dict[str, Any]:
    from .state import STAGES

    fields = {"schema_version", "id", "run_id", "operation", "stage", "attempt", "recorded_at_ms", "evidence"}
    if not isinstance(value, dict) or set(value) != fields:
        raise InterventionError("record_invalid")
    operation, evidence, attempt = value["operation"], value["evidence"], value["attempt"]
    if (
        type(value["schema_version"]) is not int or value["schema_version"] != SCHEMA_VERSION
        or value["run_id"] != run_id
        or not isinstance(operation, str) or operation not in _JOURNALED
        or not isinstance(value["stage"], str) or value["stage"] not in STAGES
        or not (attempt is None or type(attempt) is int and attempt >= 1)
        or type(value["recorded_at_ms"]) is not int or value["recorded_at_ms"] < 0
        or not isinstance(evidence, dict) or set(evidence) != set(_JOURNALED[operation][2])
    ):
        raise InterventionError("record_invalid")
    for name, pattern in _JOURNALED[operation][2].items():
        item = evidence[name]
        if pattern is None:
            if not isinstance(item, list) or not item or item != [gate for gate in _GATES if gate in item]:
                raise InterventionError("record_invalid")
        elif not isinstance(item, str) or not pattern.fullmatch(item):
            raise InterventionError("record_invalid")
    if value["id"] != _identifier(run_id, operation, value["stage"], attempt, evidence):
        raise InterventionError("record_invalid")
    return value


def _read_rows(store: Any, run_id: str) -> tuple[str, dict[str, dict[str, Any]], int, list[str]]:
    """Return the measured range, the valid rows by ID, the number of unusable rows, and unsettled declarations."""
    try:
        with closing(store._connect(run_id, read_only=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_TABLE,)).fetchone() is None:
                return "none", {}, 0, []
            raw = db.execute(f"SELECT id, payload FROM {_TABLE} LIMIT ?", (_MAX_ROWS + 1,)).fetchall()
    except sqlite3.Error:
        return "partial", {}, 1, []
    coverage, rows, pending = "partial", {}, []
    invalid = int(len(raw) > _MAX_ROWS)
    for identifier, payload in raw[:_MAX_ROWS]:
        if identifier == _START_ID and payload == _START:
            coverage = "full"
            continue
        if isinstance(identifier, str) and (match := _PENDING.fullmatch(identifier)):
            pending.append(match[1])
            continue
        try:
            record = _validate(json.loads(payload), run_id)
            if record["id"] != identifier:
                raise InterventionError("record_invalid")
            rows[identifier] = record
        except (ValueError, TypeError, RecursionError):
            invalid += 1
    return ("partial" if invalid else coverage), rows, invalid, pending


def _intake_evidence(store: Any, run_id: str) -> tuple[set[tuple[str, str]], set[str], bool]:
    """Read finished HOLD releases and abandoned queue entries, without creating the database."""
    from .issue_intake import IssueIntakeStore

    path = IssueIntakeStore(store.state_dir).path
    if not path.exists():
        return set(), set(), True
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=30)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            releases = set(db.execute("SELECT decision_id, release_id FROM intake_releases WHERE run_id=?",
                                      (run_id,))) if "intake_releases" in tables else set()
            abandoned = {row[0] for row in db.execute(
                "SELECT queue_id FROM intake_dispatch WHERE run_id=? AND reason='abandoned'",
                (run_id,))} if "intake_dispatch" in tables else set()
        return releases, abandoned, True
    except sqlite3.Error:
        return set(), set(), False


def _answered_questions(state: dict[str, Any]) -> set[str]:
    clarification = state.get("clarification")
    answers = clarification.get("answers", []) if isinstance(clarification, dict) else []
    artifact = state["stages"]["requirements"].get("artifact")
    resolved = artifact.get("clarification_resolutions", []) if isinstance(artifact, dict) else []
    items = [*answers, *(resolved if isinstance(resolved, list) else [])]
    return {item["question_id"] for item in items if isinstance(item, dict)
            and isinstance(item.get("question_id"), str) and _QUESTION.fullmatch(item["question_id"])}


def _approved_gates(state: dict[str, Any]) -> set[tuple[str, str]]:
    return {(stage, gate) for gate, key in (("operator", "operator_approvals"), ("change_risk", "risk_approvals"))
            for stage in state.get(key, {})}


def _expectation_approvals(state: dict[str, Any]) -> set[tuple[str, str]]:
    value = state.get("expectation_approval")
    return set() if value is None else {(value["spec_review_sha256"], value["plan_sha256"])}


def _matches(record: dict[str, Any], state: dict[str, Any], completed: dict[str, set[Any]],
             intake_readable: bool) -> bool:
    """Tell whether the operation's own evidence still confirms this row."""
    evidence, operation, stage = record["evidence"], record["operation"], record["stage"]
    history = state["stages"][stage]["history"]
    if operation == "retry_declared":
        attempt = record["attempt"]  # An undone attempt is no longer in the history.
        return attempt is not None and attempt <= len(history) + 1 and \
            _latest_block(history[:attempt - 1]) == evidence["prior_review_sha256"]
    if record["attempt"] is not None and record["attempt"] > len(history):
        return False
    if operation == "stage_approval":
        if record["attempt"] is None:
            return False
        entry = history[record["attempt"] - 1]
        return entry["status"] == "passed" and all(
            (stage, gate) in completed["stage_approval"] for gate in evidence["gates"]
        ) and all(entry[key] == evidence[key] for key in ("artifact_sha256", "review_sha256"))
    if operation == "expectation_approval":
        return (evidence["spec_review_sha256"], evidence["plan_sha256"]) in completed[operation]
    if operation == "clarification_answer":
        return evidence["question_id"] in completed[operation]
    if operation == "issue_hold_release":
        return not intake_readable or (evidence["decision_id"], evidence["release_id"]) in completed[operation]
    if operation == "queue_abandon":
        return not intake_readable or evidence["queue_id"] in completed[operation]
    # The last attempt may have been running without a live process, and changed since.
    attempts = record["attempt"] or 0
    return evidence["history_sha256"] in {digest(history[:attempts]), digest(history[:max(0, attempts - 1)])}


def summary(store: Any, state: dict[str, Any]) -> dict[str, Any]:
    """Count completed operations and say which part of the run was measured."""
    run_id = state["run_id"]
    coverage, rows, invalid, pending = _read_rows(store, run_id)
    releases, abandoned, intake_readable = _intake_evidence(store, run_id)
    completed: dict[str, set[Any]] = {
        "stage_approval": _approved_gates(state),
        "expectation_approval": _expectation_approvals(state),
        "clarification_answer": _answered_questions(state),
        "issue_hold_release": releases,
        "queue_abandon": abandoned,
    }
    records = []
    declared: dict[tuple[str, int, str], dict[str, Any]] = {}
    answered_at: dict[str, int] = {}
    seen: dict[str, set[Any]] = {name: set() for name in completed}
    for record in rows.values():
        if not _matches(record, state, completed, intake_readable):
            invalid += 1
            coverage = "partial"
            continue
        operation, evidence = record["operation"], record["evidence"]
        if operation == "stage_approval":
            seen[operation].update((record["stage"], gate) for gate in evidence["gates"])
        elif operation == "expectation_approval":
            seen[operation].add((evidence["spec_review_sha256"], evidence["plan_sha256"]))
        elif operation == "clarification_answer":
            seen[operation].add(evidence["question_id"])
            answered_at[evidence["question_id"]] = record["attempt"] or 0
        elif operation == "issue_hold_release":
            seen[operation].add((evidence["decision_id"], evidence["release_id"]))
        elif operation == "queue_abandon":
            seen[operation].add(evidence["queue_id"])
        elif operation == "retry_declared":
            declared[record["stage"], record["attempt"], evidence["attempt_started_at_ms"]] = record
            continue
        category, assurance, _fields = _JOURNALED[operation]
        records.append({**{key: record[key] for key in ("id", "operation", "stage", "attempt", "recorded_at_ms")},
                        "category": category, "assurance": assurance, "evidence": evidence})

    unmeasured = []
    for operation, items in completed.items():
        for item in sorted(items - seen[operation]):
            missing: dict[str, Any] = {"category": _JOURNALED[operation][0], "operation": operation,
                                       "reason": "completed_without_record"}
            if operation == "stage_approval":
                missing.update(stage=item[0], gate=item[1])
            else:
                missing["evidence_id"] = item[1] if isinstance(item, tuple) else item
            unmeasured.append(missing)
    unmeasured.extend({"category": _JOURNALED[operation][0], "operation": operation,
                       "reason": "declaration_not_completed"} for operation in sorted(pending))
    if not intake_readable:
        unmeasured.extend({"category": category, "operation": operation, "reason": "evidence_unreadable"}
                          for category, operation in (("added_information", "issue_hold_release"),
                                                      ("stop", "queue_abandon")))

    interrupted = timeouts = 0
    retries: dict[tuple[str, str, str], dict[str, Any]] = {}

    def retry(stage: str, attempt: int, reason: str, prior: str, at: int | None, artifact: str | None = None) -> None:
        # Repeating the same reason for the same BLOCK, as after a timeout, is still one operation.
        item = retries.setdefault((stage, prior, reason), {
            "id": _identifier(run_id, "retry_" + reason, stage, None, {"prior_review_sha256": prior}),
            "operation": "retry_" + reason, "stage": stage, "attempt": attempt, "recorded_at_ms": at,
            "category": _RETRY_REASONS.get(reason), "assurance": "declared_with_retry_reason",
            "evidence": {"prior_review_sha256": prior}})
        if artifact is not None:
            item["evidence"].setdefault("artifact_stable_sha256", artifact)

    def reason_lost(stage: str, attempt: int | None) -> None:
        # The lost reason could have been either of these.
        unmeasured.extend({"category": category, "operation": "retry", "stage": stage, "attempt": attempt,
                           "reason": "retry_reason_not_saved"} for category in ("correction", "added_information"))

    refused = {(stage, entry["attempt"], str(entry.get("started_at_ms")))
               for stage, stage_record in state["stages"].items() for entry in stage_record["history"]
               if entry.get("failure_class") in _REFUSED_RETRIES}
    automatic = {(stage, str(started)) for stage, started in store.auto_repair_attempts(run_id)}
    for key, record in declared.items():
        if key in refused:
            continue
        stage, attempt, _started = key
        retry(stage, attempt, record["evidence"]["reason_code"], record["evidence"]["prior_review_sha256"],
              record["recorded_at_ms"])
    for stage, stage_record in state["stages"].items():
        history = stage_record["history"]
        for index, entry in enumerate(history):
            interrupted += entry["status"] == "interrupted"
            timeouts += entry.get("failure_class") == "model_timeout"
            known = declared.pop((stage, entry["attempt"], str(entry.get("started_at_ms"))), None)
            saved = entry.get("regeneration")
            if (stage, str(entry.get("started_at_ms"))) in automatic \
                    or isinstance(saved, dict) and saved["reason_code"] == "auto_repair":
                continue  # no person made this retry
            if isinstance(saved, dict):
                retry(stage, entry["attempt"], saved["reason_code"], saved["prior_review_sha256"],
                      entry.get("finished_at_ms", entry.get("started_at_ms")), saved["artifact_stable_sha256"])
            elif known is None and _latest_block(history[:index]) is not None \
                    and entry.get("failure_class") not in _REFUSED_RETRIES:
                reason_lost(stage, entry["attempt"])

    # Every question after a BLOCK undid one retry. What is left in ``declared`` are those retries.
    history = state["stages"]["requirements"]["history"]
    clarification = state.get("clarification")
    questions = set(completed["clarification_answer"])
    if isinstance(clarification, dict):
        questions.add(clarification["question"]["id"])
        answered_at.setdefault(clarification["question"]["id"], len(history))
    undone = [attempt - 1 for stage, attempt, _started in declared if stage == "requirements"]
    # An automatic attempt that asked a question was undone too, and no person retried.
    kept = {str(entry.get("started_at_ms")) for entry in history}
    unasked = sum(stage == "requirements" and started not in kept for stage, started in automatic)
    for question in sorted(questions):
        position = answered_at.get(question, len(history))
        if _latest_block(history[:position]) is None:
            continue
        if question in answered_at and position in undone:
            undone.remove(position)
        elif unasked:
            unasked -= 1
        else:
            reason_lost("requirements", None)
    records.extend(item for item in retries.values() if item["category"] is not None)
    unclassified_retries = sum(item["category"] is None for item in retries.values())

    categories = {}
    for category in CATEGORIES:
        count = sum(record["category"] == category for record in records)
        measured = "full" if category == "correction" else coverage
        if any(item["category"] == category for item in unmeasured) or (measured == "none" and count):
            measured = "partial"
        # Zero is a result only where the whole run was measured.
        categories[category] = {"count": count if measured == "full" or count else None, "measured": measured}
    return {
        "run_id": run_id,
        "categories": categories,
        "records": sorted(records, key=lambda item: (item["recorded_at_ms"] or 0, item["id"])),
        "unmeasured": unmeasured,
        "invalid_records": invalid,
        "not_counted": {"interrupted_attempts": interrupted, "model_timeouts": timeouts,
                        "retries_without_a_category": unclassified_retries},
        "not_observed": list(_NOT_OBSERVED),
    }


def declare(store: Any, run_id: str, operation: str, confirm: Callable[[str, str], None]) -> dict[str, Any]:
    """Record that a person stopped or took over this run, after they confirm it."""
    def check() -> dict[str, Any]:
        state = store.load(run_id)
        if has_live_lease(state):
            raise InterventionError("stage_is_running")
        if all(record["status"] == "passed" for record in state["stages"].values()) \
                and not store.waits_for_approval(state):
            raise InterventionError("run_is_complete")
        return state

    state = check()
    stage, position = current_stage(state), position_sha256(state)
    prefix = f"pending:{operation}:{position}:"
    pending = prefix + uuid.uuid4().hex

    had_table = True

    def change_pending(*, add: bool) -> None:
        nonlocal had_table
        with closing(store._connect(run_id)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if add:
                had_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                       (_TABLE,)).fetchone() is not None
                create_table(db)
                db.execute(f"INSERT INTO {_TABLE} VALUES (?, '{{}}')", (pending,))
                return
            db.execute(f"DELETE FROM {_TABLE} WHERE id=?", (pending,))
            if not had_table and db.execute(f"SELECT 1 FROM {_TABLE}").fetchone() is None:
                db.execute(f"DROP TABLE {_TABLE}")  # An old run stays one that was never measured.

    try:
        change_pending(add=True)
    except Exception as exc:
        raise InterventionError("record_not_saved") from exc
    action = "stop" if operation == "run_stop" else "manual take-over"
    try:
        confirm(f"record a {action} of run {run_id}",
                f"stage: {stage}\nstatus: {state['stages'][stage]['status']}\n"
                "This only records what you decided. It changes no gate and does not end a process.")
    except BaseException:
        try:
            change_pending(add=False)
        except Exception:
            pass  # The row stays and shows an unsettled declaration.
        raise
    # From here on a person has decided, so the pending row stays until the record is saved.
    with store.hold_stage_admission(run_id):
        current = check()
        if position_sha256(current) != position:
            raise InterventionError("run_changed_during_confirmation")
        finished = [entry for entry in current["stages"][stage]["history"] if entry["status"] != "running"]
        record = _record(current, operation, stage,
                         {"position_sha256": position, "history_sha256": digest(finished)})
        try:
            created = _save(store, record, completes=prefix)
        except Exception as exc:
            raise InterventionError("record_not_saved") from exc
    return {"run_id": run_id, "record_id": record["id"], "operation": operation, "stage": stage,
            "attempt": record["attempt"], "created": created}


def add_parser(commands: Any, add_repo: Callable[[Any], None], add_run: Callable[[Any], None]) -> None:
    parser = commands.add_parser("interventions", help="show or record what people did in one run")
    actions = parser.add_subparsers(dest="interventions_action", required=True)
    for name, help_text in (
        ("show", "count approvals, added information, corrections, stops and take-overs"),
        ("stop", "record that a person stopped this run"),
        ("take-over", "record that a person continues this run's work by hand"),
    ):
        action = actions.add_parser(name, help=help_text)
        add_repo(action)
        add_run(action)


def run(args: Any, store: Any, confirm: Callable[[str, str], None]) -> dict[str, Any]:
    if args.interventions_action == "show":
        return summary(store, store.load_status(args.run))
    return declare(store, args.run, "run_stop" if args.interventions_action == "stop" else "manual_take_over", confirm)
