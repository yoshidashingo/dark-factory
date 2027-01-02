"""Local improvement candidates, kept apart from everything a run reads.

A candidate proposes a test or a correction of approved knowledge. A person
decides on the terminal. A decision grants nothing and changes nothing: the
change itself goes through the ordinary run or the domain knowledge approval,
and Factory records it as applied only after it has checked that result.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import closing
from typing import Any, Callable, Iterator

from . import domain_knowledge, interventions, issue_intake, retrospective, sources, storage
from .state import ADVISORY_STAGES, STAGES, StateError, requirement_repair_context


SCHEMA_VERSION = 1
KINDS = ("test_addition", "knowledge_correction")
DECISIONS = ("adopt", "hold", "reject")
_DB_NAME = "improvements.sqlite3"
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS candidates (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, "
    "registered_at_ms INTEGER NOT NULL, registered_revision TEXT NOT NULL, payload TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, "
    "candidate_id TEXT NOT NULL REFERENCES candidates(id), payload TEXT NOT NULL)",
)
_MAX_PATHS = 10
_TEXT_FIELDS = ("change", "reproduction", "expected_result")
_COPY_CHARS = 40
_TOKEN = re.compile(r"[!-~]*\Z")


class ImprovementError(ValueError):
    def __init__(self, reason_code: str):
        super().__init__(reason_code)
        self.reason_code = reason_code


def _path(store: Any):
    return store.state_dir / _DB_NAME


def _repository(repo: sources.Repository) -> str:
    return interventions.digest(issue_intake.canonical_repo_key(repo))


def _text(value: Any) -> str:
    try:
        return domain_knowledge._text(value)
    except (ValueError, UnicodeError) as exc:
        raise ImprovementError("text_invalid_or_sensitive") from exc


def _prose(value: Any) -> Iterator[str]:
    """Yield every saved text except single tokens such as IDs, digests and paths."""
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            yield from _prose(item)
    elif isinstance(value, str) and not _TOKEN.fullmatch(value):
        yield " ".join(value.split())


def _private_texts(store: Any, state: dict[str, Any], *, partial: bool) -> list[str]:
    """Collect the private text that this run still stores, only to compare with it.

    ``partial`` skips each stored candidate text that cannot be read, and keeps the others.
    The run state keeps only digests of the reviewers' prose; what the private tables hold is compared.
    """
    issue, requirements = state.get("issue") or {}, state["stages"]["requirements"]
    saved = [issue.get("title"), issue.get("body"), state.get("clarification"),
             requirements.get("artifact"), state["stages"]["spec"].get("artifact")]
    candidates: list[str] = []
    # A damaged row can also hold bytes that are no text, a number that is too long, or nesting that is too deep.
    unreadable = (StateError, sqlite3.Error, OSError, TypeError, KeyError, ValueError, RecursionError)
    try:
        with closing(store._connect(state["run_id"], read_only=True)) as db:
            for entry in requirements["history"]:
                if (requirement_repair_context(entry) or {}).get("available"):
                    try:
                        record = store._read_requirement_evidence_record(db, entry["attempt"])
                        candidates.extend(_prose(record["requirements"]))
                    except unreadable:
                        if not partial:
                            raise
            for stage in STAGES:
                if stage == "implement":
                    continue  # Kept in its own table, below.
                for entry in state["stages"][stage]["history"]:
                    if entry.get("status") == "blocked":
                        try:
                            notes = store._read_review_notes(db, state, stage, entry)
                            candidates.extend(_prose(notes["notes"] if notes else []))
                            candidates.extend(_prose(notes.get("requirements", []) if notes else []))
                            candidates.extend(_prose([
                                [finding.get("quote"), finding.get("explanation")]
                                for finding in (notes["findings"] if notes else [])
                            ]))
                        except unreadable:
                            if not partial:
                                raise
            for stage in ADVISORY_STAGES:
                for entry in state["stages"][stage]["history"]:
                    if entry.get("status") in {"blocked", "passed"}:
                        try:
                            candidates.extend(_prose(store._read_review_advisories(db, state, stage, entry)))
                        except unreadable:
                            if not partial:
                                raise
            for entry in state["stages"]["implement"]["history"]:
                if entry.get("status") == "blocked":
                    try:
                        rejection = store._read_implement_rejection(db, state, entry)
                        # Not the rejected code, which repeats unchanged lines of the repository.
                        candidates.extend(_prose(rejection["findings"] if rejection else []))
                    except unreadable:
                        if not partial:
                            raise
    except unreadable as exc:
        if not partial:
            raise ImprovementError("private_text_cannot_be_checked") from exc
    return [*_prose(saved), *candidates]


def _copies_private_text(store: Any, state: dict[str, Any], texts: list[str], *, partial: bool = False) -> bool:
    """Tell whether a text repeats a passage of the private text that the source run stores.

    ``partial`` compares with what can still be read when a stored text is gone.
    """
    saved = _private_texts(store, state, partial=partial)
    for text in (" ".join(item.split()) for item in texts):
        for start in range(max(0, len(text) - _COPY_CHARS + 1)):
            if any(text[start:start + _COPY_CHARS] in item for item in saved):
                return True
    return False


def _source(store: Any, raw: Any, *, stored: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve one saved attempt, and the retrospective that led to it, if any."""
    if stored:
        raw = {key: raw[key] for key in ("run_id", "stage", "attempt", "retrospective_id") if key in raw}
    if not isinstance(raw, dict) or not {"run_id", "stage", "attempt"} <= set(raw) <= {
        "run_id", "stage", "attempt", "retrospective_id"
    }:
        raise ImprovementError("evidence_reference_missing")
    if raw["stage"] not in STAGES or type(raw["attempt"]) is not int:
        raise ImprovementError("evidence_reference_invalid")
    try:
        state = store.load(raw["run_id"])
    except (StateError, sqlite3.Error, OSError) as exc:
        raise ImprovementError("evidence_not_found") from exc
    history = state["stages"][raw["stage"]]["history"]
    if not 1 <= raw["attempt"] <= len(history) or history[raw["attempt"] - 1]["status"] == "running":
        raise ImprovementError("evidence_not_found")
    result = retrospective.attempt_reference(raw["run_id"], raw["stage"], history[raw["attempt"] - 1])
    if "retrospective_id" in raw:
        try:
            saved = retrospective.load(store, raw["run_id"])
        except retrospective.RetrospectiveError as exc:
            raise ImprovementError("evidence_not_found") from exc
        if raw["retrospective_id"] not in saved:
            raise ImprovementError("evidence_not_found")
        result["retrospective_id"] = raw["retrospective_id"]
    return result, state


def _blob(repo: sources.Repository, revision: str, path: str) -> str | None:
    """Return the blob of a regular file at this commit, or None when it is absent."""
    data = sources.git_run(repo.root, "--literal-pathspecs", "ls-tree", "-z", "--full-tree", revision, "--", path).stdout
    if not data:
        return None
    mode, kind, blob = data.split(b"\t", 1)[0].decode("ascii").split()
    if kind != "blob" or mode not in {"100644", "100755"}:
        raise ImprovementError("target_is_not_a_regular_file")
    return blob


def _blobs(repo: sources.Repository, revision: str, raw: Any, *, required: bool) -> dict[str, str | None]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= _MAX_PATHS or any(not isinstance(p, str) for p in raw):
        raise ImprovementError("target_paths_invalid")
    if len(set(raw)) != len(raw) or any(not sources._safe_relative_path(p) or sources._is_sensitive_path(p)
                                        for p in raw):
        raise ImprovementError("target_paths_invalid")
    result = {path: _blob(repo, revision, path) for path in sorted(raw)}
    if required and None in result.values():
        raise ImprovementError("target_not_found")
    return result


def _committed_knowledge(repo: sources.Repository) -> dict[str, Any]:
    """Read approved knowledge only when the staged version is the committed one."""
    staged = sources.git_run(repo.root, "--literal-pathspecs", "ls-files", "--stage", "-z", "--",
                             domain_knowledge.PATH).stdout
    committed = _blob(repo, repo.revision, domain_knowledge.PATH)
    if committed is None or not staged or staged.split()[1].decode("ascii") != committed:
        raise ImprovementError("knowledge_is_not_committed")
    try:
        return domain_knowledge.current(repo)
    except ValueError as exc:
        raise ImprovementError("knowledge_unreadable") from exc


def _other_approvals(repo: sources.Repository, knowledge_id: str) -> list[str]:
    """List approvals of this entry that local Git already holds outside the current history.

    This covers all refs, reflogs and indexes of this repository. It cannot see another clone.
    """
    current = {event["approval_digest"] for event in _committed_knowledge(repo)["history"]}
    # History made before the storage layout changed holds the file at its old path.
    places = (domain_knowledge.PATH, storage.legacy_path(domain_knowledge.PATH))
    try:
        listed = sources.git_run(repo.root, "rev-list", "--objects", "--full-history", "--all", "--reflog",
                                 "--indexed-objects", "HEAD", "--", *places).stdout
    except sources.SourceError as exc:
        raise ImprovementError("knowledge_history_unreadable") from exc
    found = set()
    for row in listed.decode("utf-8", "surrogateescape").splitlines():
        blob, _, path = row.partition(" ")
        if path not in places:
            continue
        try:
            for event in json.loads(sources.git_run(repo.root, "cat-file", "blob", blob).stdout)["history"]:
                if any(entry["id"] == knowledge_id for entry in event["entries"]):
                    found.add(event["approval_digest"])
        except sources.SourceError as exc:
            raise ImprovementError("knowledge_history_unreadable") from exc
        except (ValueError, TypeError, KeyError, RecursionError):
            continue  # Factory refuses such a version, so it can never be the applied one.
    return sorted(found - current)


def _node(graph: dict[str, Any], identifier: Any) -> dict[str, Any]:
    node = next((item for item in graph["nodes"] if item["id"] == identifier), None)
    if node is None or node["status"] != "active":
        raise ImprovementError("target_not_found")
    return node


def _target(repo: sources.Repository, kind: str, raw: Any) -> dict[str, Any]:
    """Pin the scope of the proposal and the version of everything in it."""
    if not isinstance(raw, dict):
        raise ImprovementError("target_invalid")
    if kind == "test_addition" and set(raw) == {"paths", "change_paths"}:
        target = {"paths": _blobs(repo, repo.revision, raw["paths"], required=True),
                  "change_paths": _blobs(repo, repo.revision, raw["change_paths"], required=False)}
        if set(target["paths"]) & set(target["change_paths"]):
            raise ImprovementError("target_paths_invalid")
        return target
    if kind == "knowledge_correction" and set(raw) == {"knowledge_id", "source_paths"}:
        node = _node(_committed_knowledge(repo), raw["knowledge_id"])
        return {"knowledge_id": node["id"], "knowledge_sha256": interventions.digest(node),
                "context": node["context"],
                "source_paths": _blobs(repo, repo.revision, raw["source_paths"], required=True)}
    raise ImprovementError("target_invalid")


def propose(repo: sources.Repository, store: Any, payload: Any) -> dict[str, Any]:
    """Save one inert candidate. The same evidence, content and target give the same ID."""
    if not isinstance(payload, dict) or set(payload) != {"kind", "source", "target", *_TEXT_FIELDS}:
        raise ImprovementError("candidate_fields_invalid")
    if payload["kind"] not in KINDS:
        raise ImprovementError("candidate_kind_invalid")
    texts = {field: _text(payload[field]) for field in _TEXT_FIELDS}
    source, state = _source(store, payload["source"])
    if _copies_private_text(store, state, list(texts.values())):
        raise ImprovementError("text_copies_private_evidence")
    candidate = {"schema_version": SCHEMA_VERSION, "repository_sha256": _repository(repo), "kind": payload["kind"],
                 "source": source, "target": _target(repo, payload["kind"], payload["target"]), **texts}
    identifier = interventions.digest(candidate)
    with _database(store, create=True) as db, db:
        cursor = db.execute(
            "INSERT OR IGNORE INTO candidates (id, registered_at_ms, registered_revision, payload) VALUES (?, ?, ?, ?)",
            (identifier, int(time.time() * 1_000), repo.revision, json.dumps(candidate, sort_keys=True)))
        created = cursor.rowcount == 1
    return {"candidate_id": identifier, "created": created, "state": _view(repo, store, identifier)["state"]}


def _database(store: Any, *, create: bool = False) -> Any:
    try:
        db = retrospective.open_private_db(_path(store), _SCHEMA, create=create)
    except (OSError, sqlite3.Error) as exc:
        raise ImprovementError("candidate_store_unavailable") from exc
    if db is None:
        raise ImprovementError("unknown_candidate")
    return closing(db)


def _load(db: sqlite3.Connection, identifier: Any) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Read one candidate with its history, and refuse damaged rows."""
    row = db.execute("SELECT payload, registered_at_ms, registered_revision FROM candidates WHERE id=?",
                     (identifier,)).fetchone()
    if row is None:
        raise ImprovementError("unknown_candidate")
    try:
        candidate = json.loads(row[0])
        events = []
        for event_id, payload in db.execute("SELECT id, payload FROM events WHERE candidate_id=? ORDER BY seq",
                                            (identifier,)):
            event = json.loads(payload)
            if interventions.digest(event) != event_id or event["candidate_id"] != identifier:
                raise ValueError
            events.append(event)
        if interventions.digest(candidate) != identifier:
            raise ValueError
    except (ValueError, TypeError, KeyError) as exc:
        raise ImprovementError("candidate_record_changed") from exc
    return candidate, {"registered_at_ms": row[1], "registered_revision": row[2]}, events


def _append(db: sqlite3.Connection, event: dict[str, Any]) -> None:
    db.execute("INSERT INTO events (id, candidate_id, payload) VALUES (?, ?, ?)",
               (interventions.digest(event), event["candidate_id"], json.dumps(event, sort_keys=True)))


def _evidence_problems(repo: sources.Repository, store: Any, candidate: dict[str, Any]) -> list[str]:
    if candidate["repository_sha256"] != _repository(repo):
        return ["candidate_belongs_to_another_repository"]
    saved = candidate["source"]
    try:
        current, _state = _source(store, saved, stored=True)
    except ImprovementError as exc:
        return [exc.reason_code]
    return [] if current == saved else ["evidence_changed"]


def _target_problems(repo: sources.Repository, candidate: dict[str, Any]) -> list[str]:
    saved = candidate["target"]
    raw = {key: list(value) if isinstance(value, dict) else value for key, value in saved.items()
           if key not in {"knowledge_sha256", "context"}}
    try:
        return [] if _target(repo, candidate["kind"], raw) == saved else ["target_version_changed"]
    except ImprovementError as exc:
        return [exc.reason_code]


def _state_of(events: list[dict[str, Any]], evidence: list[str], target: list[str]) -> str:
    if not events:
        return "proposed"
    if events[-1]["type"] == "applied":
        return "applied"
    decision = events[-1]["decision"]
    if decision == "adopt":
        # The adopted change itself also changes the target, so this is not yet out of date.
        return "adopted_but_out_of_date" if evidence else "adopted_target_changed" if target else "adopted"
    return {"hold": "held", "reject": "rejected"}[decision]


def _view(repo: sources.Repository, store: Any, identifier: Any) -> dict[str, Any]:
    with _database(store) as db:
        candidate, registration, events = _load(db, identifier)
    evidence, target = _evidence_problems(repo, store, candidate), []
    if not (events and events[-1]["type"] == "applied"):
        target = _target_problems(repo, candidate)
    state = _state_of(events, evidence, target)
    again = "Check the proposal against the current version and register it again."
    if state == "adopted_target_changed":
        again = ("If the reviewed change of this candidate is in HEAD, link it with `factory improvement applied`. "
                 "Otherwise: " + again)
    return {"candidate_id": identifier, "state": state, "problems": evidence + target,
            "next_step": again if evidence + target and state != "applied" else None,
            **registration, "candidate": candidate, "history": events}


def decide(repo: sources.Repository, store: Any, identifier: str, decision: str, reason: str,
           confirm: Callable[[str, str], None]) -> dict[str, Any]:
    """Save a person's decision. Adoption only means that the ordinary change may begin."""
    if decision not in DECISIONS:
        raise ImprovementError("decision_invalid")
    reason = _text(reason)

    def check(repo: sources.Repository, db: sqlite3.Connection) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        candidate, _registration, events = _load(db, identifier)
        if events and events[-1]["type"] == "applied":
            raise ImprovementError("already_applied")
        problems = _evidence_problems(repo, store, candidate)
        if "candidate_belongs_to_another_repository" in problems:
            raise ImprovementError(problems[0])
        if decision == "adopt":
            problems += _target_problems(repo, candidate)
            if problems:
                raise ImprovementError(problems[0])
        return candidate, events

    with _database(store) as db:
        candidate, seen = check(repo, db)
    try:
        # Not through _source: the run can still be compared when only its retrospective is gone.
        source_state = store.load(candidate["source"]["run_id"])
    except (StateError, sqlite3.Error, OSError) as exc:
        if decision == "adopt":
            raise ImprovementError("evidence_not_found") from exc
        source_state = None  # A candidate whose run is gone can still be held or rejected.
    if source_state is not None and _copies_private_text(
            store, source_state, [reason], partial=decision != "adopt"):
        raise ImprovementError("text_copies_private_evidence")
    details = domain_knowledge._visible
    confirm(f"{decision} improvement candidate {identifier}", "\n".join(
        [f"{key}: {details(candidate[key])}" for key in ("kind", "source", "target", *_TEXT_FIELDS)]
        + [f"reason: {details(reason)}", "Adoption changes no test, knowledge or gate by itself."]))
    repo = sources.Repository(repo.root)  # HEAD may have moved while the person was reading.
    with _database(store, create=True) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if check(repo, db)[1] != seen:
            raise ImprovementError("candidate_changed_during_confirmation")
        event = {"type": "decision", "candidate_id": identifier, "sequence": len(seen) + 1, "decision": decision,
                 "reason": reason, "revision": repo.revision, "decided_at_ms": int(time.time() * 1_000)}
        if candidate["kind"] == "knowledge_correction" and decision == "adopt":
            event["other_known_approvals"] = _other_approvals(repo, candidate["target"]["knowledge_id"])
        _append(db, event)
    return _view(repo, store, identifier)


def _implementation_started_at(store: Any, state: dict[str, Any]) -> int:
    """Return when the first implementation attempt started, also in the runs that this one recovers.

    An attempt without a time makes the start unknown. It can be a harmless refusal before the
    work began, but Factory 0.11.0 saved a worker that failed midway in the same way.
    """
    first, seen = None, set()
    while True:
        seen.add(state["run_id"])
        for entry in state["stages"]["implement"]["history"]:
            if "started_at_ms" not in entry:
                raise ImprovementError("implementation_start_unknown")
            first = entry["started_at_ms"] if first is None else min(first, entry["started_at_ms"])
        source = (state.get("recovery") or {}).get("from_run")
        if source is None:
            return first or 0
        try:
            if source in seen:
                raise StateError("Recovery refers to itself")
            state = store.load(source)
        except (StateError, sqlite3.Error, OSError) as exc:
            raise ImprovementError("implementation_start_unknown") from exc


def _applied_test(repo: sources.Repository, store: Any, candidate: dict[str, Any], decision: dict[str, Any],
                  run_id: str, scenario_sha256: str | None) -> dict[str, Any]:
    """Check that an approved, verified run made this change and that HEAD contains it."""
    from . import delivery

    try:
        receipt = delivery.create_receipt(repo, store, run_id, scenario_sha256=scenario_sha256)
        state = store.load(run_id)
    except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
        raise ImprovementError("run_is_not_verified_and_approved") from exc
    if _implementation_started_at(store, state) < decision["decided_at_ms"]:
        raise ImprovementError("change_began_before_adoption")
    target, commit = candidate["target"], receipt["identity"]["candidate_sha"]
    expected = {**target["paths"], **target["change_paths"]}
    if any(_blob(repo, state["revision"], path) != blob for path, blob in expected.items()):
        raise ImprovementError("target_version_changed")
    changed = {path: _blob(repo, commit, path) for path in expected}
    if any(changed[path] in {None, blob} for path, blob in target["change_paths"].items()):
        raise ImprovementError("run_did_not_change_the_target")
    at_head = {path: _blob(repo, repo.revision, path) for path in expected}
    if any(at_head[path] != changed[path] for path in target["change_paths"]):
        raise ImprovementError("change_is_not_in_head")
    if any(at_head[path] not in {expected[path], changed[path]} for path in target["paths"]):
        raise ImprovementError("target_version_changed")
    return {"route": "factory_run", "run_id": run_id, "base_revision": state["revision"], "commit": commit, "head_revision": repo.revision,
            "receipt_sha256": receipt["receipt_sha256"],
            "changed_paths": {path: changed[path] for path in target["change_paths"]},
            "implement_review_sha256": receipt["provenance"]["implement_review_sha256"],
            "verify_review_sha256": receipt["provenance"]["verify_review_sha256"],
            "passed_checks": [item["id"] for item in receipt["verification"]["checks"] if item["passed"] is True]}


def _applied_knowledge(repo: sources.Repository, candidate: dict[str, Any], decision: dict[str, Any],
                       approval: str) -> dict[str, Any]:
    """Check that the committed version of this entry directly follows the adopted one.

    An approval has no time. It is refused when local Git already held it at adoption;
    an approval that was made earlier in another clone cannot be recognized.
    """
    graph, target = _committed_knowledge(repo), candidate["target"]
    versions = [(event, entry) for event in graph["history"]
                for entry in event["entries"] if entry["id"] == target["knowledge_id"]]
    if len(versions) < 2 or versions[-1][0]["approval_digest"] != approval:
        raise ImprovementError("approval_is_not_the_current_knowledge_version")
    if approval in decision["other_known_approvals"]:
        raise ImprovementError("change_began_before_adoption")
    entry = versions[-1][1]
    if interventions.digest(versions[-2][1]) != target["knowledge_sha256"]:
        raise ImprovementError("target_version_changed")
    evidence = entry["evidence"]
    if target["source_paths"].get(evidence.get("path"), "") != evidence.get("blob"):
        raise ImprovementError("change_does_not_use_the_proposed_source")
    return {"route": "domain_knowledge_approval", "approval_digest": approval, "head_revision": repo.revision,
            "approval_order": "not_in_this_repository_at_adoption",
            "knowledge_id": entry["id"], "knowledge_sha256": interventions.digest(entry),
            "source": {"path": evidence["path"], "blob": evidence["blob"], "revision": evidence["revision"]}}


def apply_result(repo: sources.Repository, store: Any, identifier: str, confirm: Callable[[str, str], None], *,
                 run_id: str | None = None, knowledge_approval: str | None = None,
                 scenario_sha256: str | None = None) -> dict[str, Any]:
    """Link an adopted candidate to the reviewed change. This makes no change itself.

    Factory checks where the change came from. Only a person can say that it does what was proposed.
    """
    def check(db: sqlite3.Connection) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
        current = sources.Repository(repo.root)
        candidate, _registration, events = _load(db, identifier)
        if events and events[-1]["type"] == "applied":
            raise ImprovementError("already_applied")
        if not events or events[-1]["decision"] != "adopt":
            raise ImprovementError("candidate_is_not_adopted")
        problems = _evidence_problems(current, store, candidate)
        if problems:
            raise ImprovementError(problems[0])
        if candidate["kind"] == "test_addition" and run_id is not None and knowledge_approval is None:
            result = _applied_test(current, store, candidate, events[-1], run_id, scenario_sha256)
        elif candidate["kind"] == "knowledge_correction" and knowledge_approval is not None and run_id is None:
            result = _applied_knowledge(current, candidate, events[-1], knowledge_approval)
        else:
            raise ImprovementError("wrong_kind_of_result")
        return candidate, events, result

    with _database(store) as db:
        seen = check(db)
    candidate, _events, result = seen
    details = domain_knowledge._visible
    confirm(f"link improvement candidate {identifier} to its change", "\n".join(
        [f"{key}: {details(candidate[key])}" for key in ("kind", "source", "target", *_TEXT_FIELDS)]
        + [f"result: {details(result)}",
           "Factory did not compare the change with the proposal. Confirm only if you read the change "
           "and it implements this candidate."]))
    with _database(store, create=True) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if check(db) != seen:
            raise ImprovementError("candidate_changed_during_confirmation")
        _append(db, {"type": "applied", "candidate_id": identifier, "sequence": len(seen[1]) + 1, "result": result,
                     "match_with_proposal": "confirmed_by_person",
                     "decision_sha256": interventions.digest(seen[1][-1]),
                     "recorded_at_ms": int(time.time() * 1_000)})
    return _view(repo, store, identifier)


def add_parser(commands: Any, add_repo: Callable[[Any], None], add_holdout: Callable[[Any], None]) -> None:
    parser = commands.add_parser("improvement", help="manage improvement candidates that no run reads")
    actions = parser.add_subparsers(dest="improvement_action", required=True)
    add_repo(actions.add_parser("propose", help="save one candidate from a JSON object on stdin"))
    add_repo(actions.add_parser("list", help="list candidates and their state"))
    parsers = {name: actions.add_parser(name, help=text) for name, text in (
        ("show", "show one candidate, its evidence and its history"),
        ("decide", "save a person's decision; it changes nothing else"),
        ("applied", "link an adopted candidate to its reviewed change, after a person confirms it"),
    )}
    for action in parsers.values():
        add_repo(action)
        action.add_argument("--candidate", required=True, help="candidate ID")
    parsers["decide"].add_argument("--decision", choices=DECISIONS, required=True)
    parsers["decide"].add_argument("--reason", required=True)
    result = parsers["applied"].add_mutually_exclusive_group(required=True)
    result.add_argument("--run", help="verified run that added the test")
    result.add_argument("--knowledge-approval", help="approval digest of the applied domain knowledge")
    add_holdout(parsers["applied"])


def run(args: Any, repo: sources.Repository, store: Any, confirm: Callable[[str, str], None],
        read_payload: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    if args.improvement_action == "propose":
        return propose(repo, store, read_payload())
    if args.improvement_action == "list":
        if not _path(store).exists():
            return {"candidates": []}
        with _database(store) as db:
            identifiers = [row[0] for row in db.execute("SELECT id FROM candidates ORDER BY seq")]
        views = [_view(repo, store, identifier) for identifier in identifiers]
        return {"candidates": [{"candidate_id": view["candidate_id"], "kind": view["candidate"]["kind"],
                                "state": view["state"], "problems": view["problems"]} for view in views]}
    if args.improvement_action == "show":
        return _view(repo, store, args.candidate)
    if args.improvement_action == "decide":
        return decide(repo, store, args.candidate, args.decision, args.reason, confirm)
    scenario = None
    if args.holdout_scenario is not None:
        from . import delivery

        scenario = delivery.load_holdout_scenario(args.holdout_scenario, repo.root)["sha256"]
    return apply_result(repo, store, args.candidate, confirm, run_id=args.run,
                        knowledge_approval=args.knowledge_approval, scenario_sha256=scenario)
