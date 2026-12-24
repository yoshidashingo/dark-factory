"""Local retrospective of one run that has finished or stopped.

It reads the validated run state and saves IDs, codes and digests only. Review
prose, issue text, answers and model output are never copied. Facts and
hypotheses about causes are kept in separate fields.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

from . import expectations, interventions
from .state import STAGES, StateError, Store, spec_acceptance_mapping_projection, spec_repair_context


SCHEMA_VERSION = 1
_DB_NAME = "retrospectives.sqlite3"
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS retrospectives ("
    "seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, run_id TEXT NOT NULL, payload TEXT NOT NULL)",
)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_ENVIRONMENT_FAILURES = frozenset({"model_timeout", "preview_start_failed"})


class RetrospectiveError(ValueError):
    def __init__(self, reason_code: str):
        super().__init__(reason_code)
        self.reason_code = reason_code


def open_private_db(path: Path, schema: tuple[str, ...], *, create: bool) -> sqlite3.Connection | None:
    """Open an owner-only local database. Return None when it does not exist yet."""
    if create:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        os.close(os.open(path, flags, 0o600))
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or (
        os.name != "nt" and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077)
    ):
        raise OSError("local record store is not a private regular file")
    db = sqlite3.connect(f"{path.as_uri()}?mode={'rw' if create else 'ro'}", uri=True, timeout=30)
    try:
        if create:
            for statement in schema:
                db.execute(statement)
    except sqlite3.Error:
        db.close()
        raise
    return db


def attempt_reference(run_id: str, stage: str, entry: dict[str, Any]) -> dict[str, Any]:
    """Point to one saved attempt so that another run or attempt cannot stand in for it."""
    reference = {"run_id": run_id, "stage": stage, "attempt": entry["attempt"],
                 "attempt_sha256": interventions.digest(entry)}
    for key in ("artifact_sha256", "candidate_artifact_sha256", "review_sha256"):
        if key in entry:
            reference[key] = entry[key]
    return reference


def _reason_is_saved(entry: dict[str, Any]) -> bool:
    if entry["status"] in {"passed", "blocked"}:
        return "reviewer_verdict" in entry
    return entry["status"] == "interrupted" or entry.get("failure_class", "unknown") != "unknown"


def _observation(run_id: str, stage: str, entry: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {"stage": stage, "attempt": entry["attempt"], "status": entry["status"],
                              "reference": attempt_reference(run_id, stage, entry)}
    for key in ("reviewer_verdict", "checks_verdict", "stop_source", "reason_code", "failed_check_ids",
                "failure_class"):
        if key in entry:
            result[key] = entry[key]
    if entry["status"] == "interrupted":
        result["interruption_reason"] = entry["cause_code"]
    if "reason_code" in result:
        result["reason_code_source"] = {"none": "none", "deterministic_only": "deterministic_checks"}.get(
            entry.get("stop_source"), "reviewer_statement")
    # Only IDs that the host itself issued. Others are reviewer text.
    if entry.get("feedback_status") == "identified":
        result["feedback_ids"] = entry["feedback_ids"]
    findings = _findings(stage, entry)
    if findings:
        # What the reviewer claims about the candidate. Factory did not confirm it.
        result["reviewer_statements"] = findings
    return result


def _findings(stage: str, entry: dict[str, Any]) -> list[dict[str, str]]:
    context: Any = None
    if stage == "requirements":
        context = entry.get("requirement_repair")
    elif stage == "spec":
        context = spec_repair_context(entry)
    keys = ("requirement_id", "criterion_id", "evidence_id", "gap_kind")
    return [{key: item[key] for key in keys if isinstance(item.get(key), str)}
            for item in (context["findings"] if isinstance(context, dict) else [])]


_Attempt = tuple[str, dict[str, Any]]


def _started_normally(item: _Attempt) -> bool:
    """Tell whether all earlier stages had passed. An attempt that was refused before that saves no prerequisites."""
    prerequisites = item[1].get("prerequisites")
    return isinstance(prerequisites, dict) and set(STAGES[:STAGES.index(item[0])]) <= set(prerequisites)


def _certainly_before(left: _Attempt, right: _Attempt) -> bool:
    """Order two attempts by what the run enforces, not by the clock, which can be set back.

    A passed stage never runs again, so all its attempts precede a later stage that started normally.
    """
    if left[0] == right[0]:
        return left[1]["attempt"] < right[1]["attempt"]
    return STAGES.index(left[0]) < STAGES.index(right[0]) and _started_normally(right)


def _clock_contradicts(entries: list[_Attempt]) -> bool:
    latest = 0
    for item in entries:
        if _started_normally(item) and "started_at_ms" in item[1]:
            if item[1]["started_at_ms"] < latest:
                return True
            latest = item[1].get("finished_at_ms", item[1]["started_at_ms"])
    return False


def _first_divergence(entries: list[_Attempt]) -> tuple[_Attempt | None, list[dict[str, Any]], str]:
    """Return the first attempt that is known to have diverged, what may precede it, and how sure that is."""
    diverged = [item for item in entries if item[1]["status"] != "passed" and _reason_is_saved(item[1])]
    earliest = [item for item in diverged if not any(_certainly_before(other, item) for other in diverged)]
    # Prefer an attempt whose place in the run is known.
    first = min(earliest, key=lambda item: not _started_normally(item), default=None)
    unknown = []
    for item in entries:
        stage, entry = item
        if item is first or first is not None and _certainly_before(first, item):
            continue
        if not _reason_is_saved(entry):
            missing = "review_record" if entry["status"] in {"passed", "blocked"} else "failure_reason"
        elif entry["status"] != "passed":
            missing = "attempt_order"
        else:
            continue
        unknown.append({"stage": stage, "attempt": entry["attempt"], "status": entry["status"], "missing": missing})
    if first is not None:
        certain = not unknown and not _clock_contradicts(entries)
        return first, unknown, "confirmed" if certain else "first_that_can_be_confirmed"
    return None, unknown, "undetermined" if unknown else "none"


def _end_point(state: dict[str, Any], people: dict[str, Any] | None) -> dict[str, Any]:
    """Return the confirmed end of this run, or say why it has not ended."""
    position = interventions.position_sha256(state)
    stage = interventions.current_stage(state)
    record = state["stages"][stage]
    if interventions.has_live_lease(state):
        raise RetrospectiveError("run_is_running")
    result = {"id": position, "stage": stage, "attempt": record["attempts"] or None,
              "ended_at_ms": record["history"][-1].get("finished_at_ms") if record["history"] else None}
    stops = [item["id"] for item in (people or {}).get("records", [])
             if item["operation"] == "run_stop" and item["evidence"]["position_sha256"] == position]
    if stops:
        return {**result, "outcome": "stopped_by_person", "stop_record_id": stops[0]}
    if record["status"] == "running":
        # The lease has expired, but nobody confirmed that the process ended.
        raise RetrospectiveError("run_is_running")
    if isinstance(state.get("clarification"), dict):
        raise RetrospectiveError("run_waits_for_clarification")
    if any(state["stages"][name]["status"] == "passed" and Store.operator_approval_status(state, name) != "approved"
           for name in state.get("approval_requirements", [])):
        raise RetrospectiveError("run_waits_for_approval")
    if record["status"] == "passed":
        return {**result, "outcome": "completed"}
    if record["status"] == "pending":
        raise RetrospectiveError(
            "run_waits_for_approval" if Store.risk_approval_status(state) in {"pending", "stale"}
            or stage == "implement" and expectations.waits_for_approval(state) else "run_has_not_ended"
        )
    return {**result, "outcome": "stopped"}


def _versions(state: dict[str, Any]) -> dict[str, Any]:
    stages = state["stages"]
    spec, preview = stages["spec"].get("artifact", {}), stages["preview"].get("artifact", {})
    recipe, commit = spec.get("recipe_digest"), preview.get("commit")
    return {
        "base_revision": state["revision"],
        "issue_sha256": state["issue_sha256"],
        "recipe_digest": recipe if isinstance(recipe, str) and _SHA256.fullmatch(recipe) else None,
        "candidate_commit": commit if isinstance(commit, str) and _OID.fullmatch(commit) else None,
        "passed_artifacts": {name: record["artifact_sha256"] for name, record in stages.items()
                             if record["status"] == "passed"},
    }


def _hypothesis(run_id: str, stage: str, entry: dict[str, Any], corrected: bool) -> list[dict[str, Any]]:
    """Suggest causes for one observation. None of them is a finding of Factory."""
    if entry["status"] == "blocked":
        codes = sorted({"candidate_" + item["gap_kind"] for item in _findings(stage, entry)})
        support, needed = "reviewer_statement_only", ["person_compares_issue_and_candidate"]
        if entry.get("checks_verdict") == "BLOCK":
            codes.append("candidate_failed_a_deterministic_check")
            support = "deterministic_check_result"
        if corrected:
            support += "_and_changed_candidate_passed"
        codes = codes or ["candidate_did_not_meet_the_review"]
    elif entry["status"] == "interrupted":
        codes, support, needed = ["process_ended_before_a_result"], "interruption_code_only", ["process_log"]
    elif entry.get("failure_class") in _ENVIRONMENT_FAILURES:
        codes, support, needed = ["environment_or_provider"], "failure_code_only", ["environment_log"]
    else:
        codes, support, needed = ["not_known"], "failure_code_only", ["failure_details"]
    reference = attempt_reference(run_id, stage, entry)
    return [{"code": code, "confirmed": False, "support": support, "reference": reference, "needed_evidence": needed}
            for code in codes]


def _judgements(state: dict[str, Any], corrections: list[dict[str, Any]]) -> dict[str, Any]:
    """List what the pinned checks confirmed, with the versions it holds for."""
    stages, versions = state["stages"], _versions(state)
    items: list[dict[str, Any]] = []
    needed: list[str] = []
    spec, verify = stages["spec"], stages["verify"]
    if verify["status"] == "passed":
        mapping = spec_acceptance_mapping_projection(spec["artifact"], stages["requirements"].get("artifact"))
        checks = verify["artifact"].get("checks")
        passed = {item["id"] for item in checks if isinstance(item, dict) and isinstance(item.get("id"), str)
                  and item.get("passed") is True} if isinstance(checks, list) else set()
        if not all(_reason_is_saved(stages[name]["history"][-1]) for name in ("requirements", "spec", "verify")):
            needed.append("independent_review_record")
        if mapping is None or mapping["mapping_status"] != "evaluated":
            needed.append("requirement_to_check_mapping")
        if not passed:
            needed.append("verification_check_results")
        if not needed:
            for row in mapping["requirements"]:
                if row["check_ids"] and passed.issuperset(row["check_ids"]):
                    items.append({
                        "code": "requirement_confirmed_by_pinned_checks", **row,
                        "references": [attempt_reference(state["run_id"], name, stages[name]["history"][-1])
                                       for name in ("requirements", "spec", "verify")],
                        "applies_when": {key: versions[key] for key in
                                         ("base_revision", "issue_sha256", "recipe_digest")},
                    })
                else:
                    needed.append("passing_check:" + row["criterion_id"])
    else:
        needed.append("passed_verification")
    for item in corrections:
        if item["result"] == "passed":
            items.append({
                "code": "changed_candidate_passed_the_same_gate",
                "references": [item["corrects"], item["reference"]],
                "applies_when": {"stage": item["stage"], "base_revision": versions["base_revision"],
                                 "issue_sha256": versions["issue_sha256"]},
            })
    return {"status": "supported" if items and not needed else
            "partly_supported" if items else "insufficient_evidence",
            "items": items, "needed_evidence": sorted(set(needed))}


def build(store: Any, run_id: str) -> dict[str, Any]:
    """Describe the current end point. The same saved input gives the same result."""
    try:
        state = store.load(run_id)
    except (StateError, sqlite3.Error, OSError) as exc:
        raise RetrospectiveError("run_history_unreadable") from exc
    try:
        people: dict[str, Any] | None = interventions.summary(store, state)
    except Exception:
        people = None  # The run can still be described without this record.
    end = _end_point(state, people)
    entries = [(stage, entry) for stage in STAGES for entry in state["stages"][stage]["history"]]

    corrections, unresolved = [], []
    for stage, entry in entries:
        for source, digest_key, attempt_key in (
            ("regeneration", "prior_review_sha256", "prior_block_attempt"),
            ("prior_block", "review_sha256", "attempt"),
        ):
            link = entry.get(source)
            if not isinstance(link, dict):
                continue
            prior = next((item for item in state["stages"][stage]["history"][:entry["attempt"] - 1]
                          if item["attempt"] == link.get(attempt_key) and item["status"] == "blocked"
                          and item["review_sha256"] == link.get(digest_key)), None)
            if prior is None:
                unresolved.append({"stage": stage, "attempt": entry["attempt"], "field": source})
            elif source == "regeneration":
                corrections.append({
                    "stage": stage, "attempt": entry["attempt"], "retry_reason": link["reason_code"],
                    "result": entry["status"], "corrects": attempt_reference(run_id, stage, prior),
                    "reference": attempt_reference(run_id, stage, entry),
                })

    first, unknown, first_status = _first_divergence(entries)
    divergence: dict[str, Any] = {"status": first_status, "unknown_before": unknown,
                                  "clock_contradicts_order": _clock_contradicts(entries)}
    if first is not None:
        stage, entry = first
        prerequisites = entry.get("prerequisites")
        divergence["expected"] = {
            "codes": ["independent_review_pass", "deterministic_checks_pass"],
            "issue_sha256": state["issue_sha256"], "base_revision": state["revision"],
            "prerequisites": prerequisites if isinstance(prerequisites, dict) else None,
        }
        divergence["observed"] = _observation(run_id, stage, entry)
        repair = store.requirement_repair_context(run_id, entry) if stage == "requirements" else None
        if repair is not None and repair["available"]:
            divergence["read_locally"] = f"factory requirement-evidence --run {run_id} --attempt {entry['attempt']}"

    final = state["stages"][end["stage"]]["history"]
    final_stop = None
    if end["outcome"] != "completed" and final and state["stages"][end["stage"]]["status"] != "pending":
        final_stop = _observation(run_id, end["stage"], final[-1])
    relation = "not_applicable"
    if first is not None and final_stop is not None:
        if final_stop["reference"]["attempt_sha256"] == interventions.digest(first[1]):
            relation = "same_event"
        elif first[0] == end["stage"] and first[1]["status"] == "blocked" and \
                (final[-1].get("prior_block") or {}).get("review_sha256") == first[1]["review_sha256"]:
            relation = "saved_link_in_the_same_stage"
        else:
            relation = "not_established"

    corrected = {item["corrects"]["attempt_sha256"] for item in corrections if item["result"] == "passed"}
    causes = []
    for index, item in enumerate([first, (end["stage"], final[-1]) if final_stop else None]):
        if item is not None and not (index and relation == "same_event"):
            causes.extend(_hypothesis(run_id, *item, interventions.digest(item[1]) in corrected))
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "end_point": end,
        "versions": _versions(state),
        "facts": {
            "first_divergence": divergence,
            "corrections": corrections,
            "final_stop": final_stop,
            "relation_between_first_divergence_and_final_stop": relation,
            "unresolved_references": unresolved,
            "reusable_judgements": _judgements(state, corrections),
        },
        "cause_hypotheses": causes,
        "interventions": {"status": "unreadable"} if people is None else {
            "status": "read", "categories": people["categories"],
            "record_ids": sorted(item["id"] for item in people["records"]),
        },
    }


def _path(store: Any) -> Path:
    return store.state_dir / _DB_NAME


def save(store: Any, value: dict[str, Any]) -> tuple[str, bool]:
    """Save once per distinct content. Return its ID and whether it is new."""
    identifier = interventions.digest(value)
    try:
        db = open_private_db(_path(store), _SCHEMA, create=True)
        assert db is not None
        with closing(db), db:
            cursor = db.execute("INSERT OR IGNORE INTO retrospectives (id, run_id, payload) VALUES (?, ?, ?)",
                                (identifier, value["run_id"], json.dumps(value, sort_keys=True)))
            return identifier, cursor.rowcount == 1
    except (OSError, sqlite3.Error) as exc:
        raise RetrospectiveError("retrospective_not_saved") from exc


def load(store: Any, run_id: str) -> dict[str, dict[str, Any]]:
    """Read the saved retrospectives of one run in the order they were made."""
    try:
        db = open_private_db(_path(store), _SCHEMA, create=False)
        if db is None:
            return {}
        with closing(db):
            rows = db.execute("SELECT id, payload FROM retrospectives WHERE run_id=? ORDER BY seq",
                              (run_id,)).fetchall()
        result = {identifier: json.loads(payload) for identifier, payload in rows}
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise RetrospectiveError("saved_retrospective_unreadable") from exc
    if any(interventions.digest(value) != identifier or value.get("run_id") != run_id
           for identifier, value in result.items()):
        raise RetrospectiveError("saved_retrospective_changed")
    return result


def add_parser(commands: Any, add_repo: Callable[[Any], None], add_run: Callable[[Any], None]) -> None:
    parser = commands.add_parser("retrospective", help="describe one finished or stopped run")
    actions = parser.add_subparsers(dest="retrospective_action", required=True)
    create = actions.add_parser("create", help="save a description of the current end point")
    show = actions.add_parser("show", help="list saved descriptions, or show one")
    for action in (create, show):
        add_repo(action)
        add_run(action)
    show.add_argument("--id", help="ID of one saved retrospective")


def run(args: Any, store: Any) -> dict[str, Any]:
    if args.retrospective_action == "create":
        value = build(store, args.run)
        identifier, created = save(store, value)
        return {"retrospective_id": identifier, "created": created, "retrospective": value}
    saved = load(store, args.run)
    if args.id is not None:
        if args.id not in saved:
            raise RetrospectiveError("unknown_retrospective")
        return {"retrospective_id": args.id, "retrospective": saved[args.id]}
    try:
        position = interventions.position_sha256(store.load(args.run))
    except (StateError, sqlite3.Error, OSError) as exc:
        raise RetrospectiveError("run_history_unreadable") from exc
    return {"run_id": args.run, "retrospectives": [
        {"retrospective_id": identifier, "end_point": value["end_point"],
         "is_current_end_point": value["end_point"]["id"] == position}
        for identifier, value in saved.items()
    ]}
