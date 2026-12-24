"""Expected results that an operator fixed before the implementation began.

An operator marks an external scenario check by giving it an
``independent_expectation``. The expectation is part of the scenario, so any
change to its basis, specification version, expected values, or observation
method changes the scenario digest that the specification pins. A person then
approves it on the terminal, and Factory accepts that approval only while the
run has no implementation attempt.

The mounted check reports raw observed values. Factory compares them here and
keeps only match, mismatch, or unavailable. A missing independent observation is
never replaced by the candidate's response.

The check and the candidate run in one container as one user, so this evidence
assumes that the candidate does not tamper with the check. Strict parsing stops
accidents and simple injection, not a hostile candidate.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import unicodedata
from typing import Any, Iterator

MARKER_PREFIX = "factory-observed:"
CONFIRMED_ASSUMES = "candidate_does_not_tamper_with_check"
MAX_VALUE = 256
MAX_TEXT = 1_000

_CHANNELS = ("response", "independent")
_TEXT_FIELDS = ("specification_version", "basis_reference", "observation_method")
_RESULTS = frozenset({"match", "mismatch", "unavailable"})
_ROWS = {"verify": "same_operator_scenario", "preview": "operator_scenario"}
_STATES = ("confirmed", "mismatch", "insufficient", "unverified")
_REASONS = frozenset(
    {
        "no_operator_scenario",
        "no_expectation_record",
        "not_run",
        "approval_missing",
        "evidence_mismatch",
        "candidate_predates_expectation",
        "earlier_candidate_not_comparable",
        "independent_observation_unavailable",
        "response_unavailable",
        "check_failed",
    }
)
_APPROVALS = frozenset({"not_required", "pending", "approved", "stale"})
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_CHECK_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_REQ_ID_RE = re.compile(r"REQ-[0-9]{3}\Z")
_APPROVAL_FIELDS = {
    "schema_version",
    "run_id",
    "scenario_sha256",
    "plan_sha256",
    "spec_artifact_sha256",
    "spec_review_sha256",
    "implementation_attempts",
    "approved_at_ms",
}


class ExpectationError(ValueError):
    """Independent expectation evidence is missing or invalid. Messages hold no private text."""


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8", "strict")).hexdigest()


# The operator's private record -------------------------------------------------


def _text(value: Any, limit: int) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > limit
        or any(unicodedata.category(char).startswith("C") for char in value)
    ):
        raise ExpectationError("Operator scenario expectation contains invalid text")
    return value


def normalize(value: Any) -> dict[str, Any]:
    """Validate one expectation. Both expected values are required."""
    if not isinstance(value, dict) or set(value) != {*_TEXT_FIELDS, "requirement_id", "expected"}:
        raise ExpectationError("Operator scenario expectation has an unsupported shape")
    expected = value["expected"]
    if not isinstance(expected, dict) or set(expected) != set(_CHANNELS):
        raise ExpectationError("Operator scenario expectation needs a response and an independent value")
    if not isinstance(value["requirement_id"], str) or not _REQ_ID_RE.fullmatch(value["requirement_id"]):
        raise ExpectationError("Operator scenario expectation needs one requirement ID")
    return {
        **{field: _text(value[field], MAX_TEXT) for field in _TEXT_FIELDS},
        "requirement_id": value["requirement_id"],
        "expected": {channel: _text(expected[channel], MAX_VALUE) for channel in _CHANNELS},
    }


def _marked(scenario: Any) -> list[dict[str, Any]]:
    checks = scenario.get("checks", []) if isinstance(scenario, dict) else []
    return [item for item in checks if "independent_expectation" in item]


def plan(scenario: Any) -> dict[str, Any] | None:
    """Return the digest-only plan that the specification pins, or None when nothing is marked."""
    marked = _marked(scenario)
    if not marked:
        return None
    value = {
        "schema_version": 1,
        "scenario_sha256": scenario["sha256"],
        "checks": [
            {
                "check_id": item["id"],
                "requirement_id": item["independent_expectation"]["requirement_id"],
                "expectation_sha256": _digest(item["independent_expectation"]),
            }
            for item in marked
        ],
    }
    return {**value, "sha256": _digest(value)}


def require_known_requirements(scenario: Any, requirements: list[dict[str, Any]]) -> None:
    known = {item["id"] for item in requirements}
    if any(item["independent_expectation"]["requirement_id"] not in known for item in _marked(scenario)):
        raise ExpectationError("Operator scenario expectation names a requirement that is not approved")


def confirmation_text(scenario: dict[str, Any], blocker: str | None = None) -> str:
    """Show the person everything that the approval fixes. This goes to the terminal only."""
    lines = [f"scenario sha256: {scenario['sha256']}"]
    if blocker is not None:
        lines = [
            f"WARNING: this run cannot be confirmed ({blocker}).",
            "An earlier candidate for the same issue was saved without the digest needed to compare it.",
            "Use a new issue, or remove independent_expectation and start a new run (shown as unverified).",
            "",
            *lines,
        ]
    for item in _marked(scenario):
        value = item["independent_expectation"]
        lines.extend(
            [
                "",
                f"check: {item['id']}",
                f"requirement: {value['requirement_id']}",
                f"specification version: {value['specification_version']}",
                f"basis: {value['basis_reference']}",
                f"observation method: {value['observation_method']}",
                f"expected response: {value['expected']['response']}",
                f"expected independent observation: {value['expected']['independent']}",
            ]
        )
    return "\n".join(lines)


def judge(stdout: str | None, expected: dict[str, str]) -> dict[str, str]:
    """Compare the values reported by the mounted check and keep only fixed results."""
    unavailable = dict.fromkeys(_CHANNELS, "unavailable")
    # A marker anywhere else, such as after an unterminated line, makes the output ambiguous.
    lines = [line for line in (stdout or "").split("\n") if MARKER_PREFIX in line]
    if len(lines) != 1 or not lines[0].startswith(MARKER_PREFIX):
        return unavailable
    try:
        # A repeated key is ambiguous, so it must not select the last value.
        pairs = json.loads(lines[0].removeprefix(MARKER_PREFIX), object_pairs_hook=list)
    except (ValueError, RecursionError):
        return unavailable
    if (
        not isinstance(pairs, list)
        or any(not isinstance(pair, tuple) or pair[0] not in _CHANNELS for pair in pairs)
        or len({pair[0] for pair in pairs}) != len(pairs)
    ):
        return unavailable
    observed = dict(pairs)
    return {
        channel: (
            "unavailable"
            if not isinstance(observed.get(channel), str)
            else "match" if observed[channel] == expected[channel] else "mismatch"
        )
        for channel in _CHANNELS
    }


def confirmed(result: Any) -> bool:
    return isinstance(result, dict) and all(result.get(channel) == "match" for channel in _CHANNELS)


# Approval, saved in the run before implementation -------------------------------


def _spec(state: dict[str, Any]) -> dict[str, Any]:
    record = state.get("stages", {}).get("spec")
    return record if isinstance(record, dict) else {}


def _spec_plan(state: dict[str, Any]) -> Any:
    artifact = _spec(state).get("artifact")
    return artifact.get("expectation_plan") if isinstance(artifact, dict) else None


class ExpectationApprovalRequired(ExpectationError):
    """Implementation has not started, so a person can still approve the expectations."""


def approve(state: dict[str, Any], scenario_sha256: str) -> bool:
    """Add the approval to a run state. The caller holds the run's write transaction.

    A current approval stays as it is, with its time; the result is then False.
    """
    spec = _spec(state)
    pinned = _spec_plan(state)
    if spec.get("status") != "passed" or not isinstance(pinned, dict):
        raise ExpectationError("Independent expectations need a passed specification that pins them")
    if pinned["scenario_sha256"] != scenario_sha256:
        raise ExpectationError("Operator scenario differs from the approved specification")
    if _implementation_started(state):
        raise ExpectationError("Implementation already started; independent expectations need a new run")
    if approval_status(state) == "approved":
        return False
    state["expectation_approval"] = {
        "schema_version": 1,
        "run_id": state["run_id"],
        "scenario_sha256": scenario_sha256,
        "plan_sha256": pinned["sha256"],
        "spec_artifact_sha256": spec["artifact_sha256"],
        "spec_review_sha256": spec["review_sha256"],
        "implementation_attempts": 0,
        "approved_at_ms": int(time.time() * 1_000),
    }
    return True


def _implementation_started(state: dict[str, Any]) -> bool:
    record = state["stages"]["implement"]
    return record["attempts"] != 0 or record["history"] != [] or record["status"] != "pending"


def validate_approval(state: dict[str, Any]) -> None:
    """Reject a damaged approval or one that was copied from another run."""
    value = state["expectation_approval"]
    if (
        not isinstance(value, dict)
        or set(value) != _APPROVAL_FIELDS
        or type(value["schema_version"]) is not int
        or value["schema_version"] != 1
        or value["run_id"] != state.get("run_id")
        or type(value["implementation_attempts"]) is not int
        or value["implementation_attempts"] != 0
        or type(value["approved_at_ms"]) is not int
        or not 1_500_000_000_000 <= value["approved_at_ms"] <= 9_999_999_999_999
        or any(
            not isinstance(value[key], str) or not _SHA256_RE.fullmatch(value[key])
            for key in _APPROVAL_FIELDS
            if key.endswith("_sha256")
        )
    ):
        raise ExpectationError("Independent expectation approval is invalid")


def approval_status(state: dict[str, Any]) -> str:
    pinned = _spec_plan(state)
    if pinned is None:
        return "not_required"
    value = state.get("expectation_approval")
    if not isinstance(value, dict):
        return "pending"
    spec = _spec(state)
    current = (
        isinstance(pinned, dict)
        and value["run_id"] == state["run_id"]
        and value["scenario_sha256"] == pinned["scenario_sha256"]
        and value["plan_sha256"] == pinned["sha256"]
        and value["spec_artifact_sha256"] == spec.get("artifact_sha256")
        and value["spec_review_sha256"] == spec.get("review_sha256")
    )
    return "approved" if current else "stale"


def waits_for_approval(state: dict[str, Any]) -> bool:
    """Tell whether only the approval of the expectations is still open before implementation."""
    return approval_status(state) in {"pending", "stale"} and not _implementation_started(state)


def require_approval(state: dict[str, Any]) -> None:
    if approval_status(state) not in {"not_required", "approved"}:
        error = ExpectationError if _implementation_started(state) else ExpectationApprovalRequired
        raise error("Independent expectations need a current approval made before implementation")


def _earlier_runs(store: Any, state: dict[str, Any], plan_sha256: str) -> Iterator[dict[str, Any]]:
    """Yield the other readable local runs that had not approved the same expectations."""
    try:
        names = sorted(path.name for path in store.runs_dir.iterdir())
    except OSError as exc:
        raise ExpectationError("Local runs could not be compared with the candidate") from exc
    for name in names:
        if name == state["run_id"]:
            continue
        try:
            other = store.load(name)
        except (ValueError, OSError, sqlite3.Error):
            continue
        if (
            approval_status(other) != "approved"
            or other["expectation_approval"]["plan_sha256"] != plan_sha256
        ):
            yield other


def _saved_edits(record: dict[str, Any], index: int) -> str | None:
    """Return the edit digest of one implement attempt. Older versions kept it only when it passed."""
    saved = record["history"][index].get("candidate_edit_sha256")
    latest = index == len(record["history"]) - 1
    return saved or ((record.get("artifact") or {}).get("edit_digest") if latest else None)


def _not_comparable(state: dict[str, Any], other: dict[str, Any], index: int) -> bool:
    record = other["stages"]["implement"]
    entry = record["history"][index]
    return (
        _saved_edits(record, index) is None
        and ("artifact_sha256" in entry or "candidate_artifact_sha256" in entry)
        and other["issue"]["url"].casefold() == state["issue"]["url"].casefold()
    )


def known_blocker(store: Any, state: dict[str, Any]) -> str | None:
    """Return the reason that already rules out confirmation, before a person approves."""
    pinned = _spec_plan(state)
    if not isinstance(pinned, dict):
        return None
    for other in _earlier_runs(store, state, pinned["sha256"]):
        if any(_not_comparable(state, other, i) for i in range(len(other["stages"]["implement"]["history"]))):
            return "earlier_candidate_not_comparable"
    return None


def earlier_candidate(store: Any, state: dict[str, Any], *, tree: str, snapshot_digest: str) -> str | None:
    """Return a reason when another local run may have built this candidate before the approval.

    A person could otherwise read a finished candidate, write matching
    expectations, and replay the candidate in a new run. The base revision is
    ignored, because moving it does not make a new candidate. An earlier run that
    had already approved the same expectations is not a problem. Unreadable runs
    cannot be compared and do not count.
    """
    record = state["stages"]["implement"]
    edits = record["artifact"]["edit_digest"]
    stable = {item.get("artifact_stable_sha256") for item in record["history"]} - {None}
    approval = state["expectation_approval"]
    reason = None
    for other in _earlier_runs(store, state, approval["plan_sha256"]):
        record = other["stages"]["implement"]
        pinned = other["stages"]["preview"].get("artifact") or {}
        same_result = pinned.get("tree") == tree or pinned.get("snapshot_digest") == snapshot_digest
        for index, item in enumerate(record["history"]):
            started = item.get("started_at_ms")
            # An attempt without a recorded time has an unknown order.
            if started is not None and started >= approval["approved_at_ms"]:
                continue
            latest = index == len(record["history"]) - 1
            if (
                _saved_edits(record, index) == edits
                or (latest and same_result)
                or item.get("artifact_stable_sha256") in stable
            ):
                return "candidate_predates_expectation"
            if _not_comparable(state, other, index):
                reason = "earlier_candidate_not_comparable"
    return reason


# Evidence of one stage ----------------------------------------------------------


def evidence(
    store: Any, state: dict[str, Any], scenario: Any, results: list[Any],
    *, commit: str, tree: str, snapshot_digest: str,
) -> dict[str, Any] | None:
    """Bind the fixed results of the marked checks to this run, approval, and candidate."""
    if _spec_plan(state) is None:
        return None
    require_approval(state)
    earlier = earlier_candidate(store, state, tree=tree, snapshot_digest=snapshot_digest)
    by_id = {item.get("id"): item for item in results if isinstance(item, dict)}
    rows = []
    for item in _marked(scenario):
        result = by_id.get(item["id"], {})
        reported = result.get("independent_expectation")
        reported = reported if isinstance(reported, dict) else {}
        channels = {
            channel: value if isinstance(value, str) and value in _RESULTS else "unavailable"
            for channel, value in ((channel, reported.get(channel)) for channel in _CHANNELS)
        }
        if "mismatch" in channels.values():
            status, reason = "mismatch", None
        elif channels["independent"] != "match":
            status, reason = "insufficient", "independent_observation_unavailable"
        elif channels["response"] != "match":
            status, reason = "insufficient", "response_unavailable"
        elif result.get("passed") is not True:
            status, reason = "insufficient", "check_failed"
        elif earlier is not None:
            status, reason = "insufficient", earlier
        else:
            status, reason = "confirmed", None
        rows.append({"check_id": item["id"], **channels, "state": status, "reason": reason})
    return {
        "schema_version": 1,
        "run_id": state["run_id"],
        "approval_sha256": _digest(state["expectation_approval"]),
        "candidate_commit": commit,
        "snapshot_digest": snapshot_digest,
        "confirmed_assumes": CONFIRMED_ASSUMES,
        "checks": rows,
    }


def _bound(value: Any, state: dict[str, Any], commit: Any, snapshot_digest: Any) -> bool:
    return (
        approval_status(state) == "approved"
        and isinstance(value, dict)
        and value.get("run_id") == state["run_id"]
        and value.get("approval_sha256") == _digest(state["expectation_approval"])
        and isinstance(commit, str)
        and value.get("candidate_commit") == commit
        and isinstance(snapshot_digest, str)
        and value.get("snapshot_digest") == snapshot_digest
        and value.get("confirmed_assumes") == CONFIRMED_ASSUMES
        and isinstance(value.get("checks"), list)
        and [item.get("check_id") for item in value["checks"]]
        == [item["check_id"] for item in _spec_plan(state)["checks"]]
    )


def passes(value: Any, state: dict[str, Any], *, commit: Any, snapshot_digest: Any) -> bool:
    """Gate rule: a run without marked checks passes; marked checks must all be confirmed."""
    if _spec_plan(state) is None:
        return value is None
    return _bound(value, state, commit, snapshot_digest) and all(
        item.get("state") == "confirmed" and confirmed(item) for item in value["checks"]
    )


def attach(rows: list[dict[str, Any]], artifact: dict[str, Any]) -> None:
    """Save the evidence on the scenario check row, which is kept for blocked stages too."""
    if "expectation_evidence" in artifact:
        for row in rows:
            if row["id"] in _ROWS.values():
                row["expectation_evidence"] = artifact["expectation_evidence"]


def receipt(state: dict[str, Any], value: Any, *, commit: Any, snapshot_digest: Any) -> dict[str, Any] | None:
    """Return the digest-only receipt block, or None for a run without marked checks."""
    if not passes(value, state, commit=commit, snapshot_digest=snapshot_digest):
        raise ExpectationError("Independent expectation evidence is missing, failed, or stale")
    pinned = _spec_plan(state)
    if pinned is None:
        return None
    return {
        "state": "confirmed",
        "confirmed_assumes": CONFIRMED_ASSUMES,
        "approval_sha256": value["approval_sha256"],
        "plan_sha256": pinned["sha256"],
        "checks": [
            {"check_id": item["check_id"], "requirement_id": item["requirement_id"], "state": "confirmed"}
            for item in pinned["checks"]
        ],
    }


def valid_receipt(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"state", "confirmed_assumes", "approval_sha256", "plan_sha256", "checks"}
        and value["state"] == "confirmed"
        and value["confirmed_assumes"] == CONFIRMED_ASSUMES
        and all(
            isinstance(value[key], str) and _SHA256_RE.fullmatch(value[key])
            for key in ("approval_sha256", "plan_sha256")
        )
        and isinstance(value["checks"], list)
        and bool(value["checks"])
        and all(
            isinstance(item, dict)
            and set(item) == {"check_id", "requirement_id", "state"}
            and isinstance(item["check_id"], str)
            and _CHECK_ID_RE.fullmatch(item["check_id"])
            and isinstance(item["requirement_id"], str)
            and _REQ_ID_RE.fullmatch(item["requirement_id"])
            and item["state"] == "confirmed"
            for item in value["checks"]
        )
    )


# Display ------------------------------------------------------------------------


def report(state: dict[str, Any]) -> dict[str, Any]:
    """Show the latest saved result of every external scenario check."""

    def artifact(stage: str) -> dict[str, Any]:
        value = state["stages"][stage].get("artifact")
        return value if isinstance(value, dict) else {}

    approval = approval_status(state)
    pinned = _spec_plan(state)
    marked = {item["check_id"] for item in pinned["checks"]} if isinstance(pinned, dict) else set()
    source = None
    saved: Any = None
    for stage, check_id in _ROWS.items():
        # Check rows are kept when a stage is blocked, but its artifact is not.
        rows = state.get("checks", {}).get(stage, [])
        row = next((item for item in rows if isinstance(item, dict) and item.get("id") == check_id), None)
        if row is not None:
            source, saved = stage, row.get("expectation_evidence")
            break
    # A blocked preview saves no candidate artifact to compare with; its evidence still names this run.
    candidate = artifact("preview") if source == "verify" else None
    if isinstance(saved, dict) and candidate is None:
        candidate = {"commit": saved.get("candidate_commit"), "snapshot_digest": saved.get("snapshot_digest")}
    candidate = candidate or {}
    bound = _bound(saved, state, candidate.get("commit"), candidate.get("snapshot_digest"))
    by_id = {item["check_id"]: item for item in saved["checks"]} if bound else {}
    checks = []
    for identifier in sorted(marked):
        item = by_id.get(identifier)
        if item is None:
            reason = (
                "approval_missing"
                if approval != "approved"
                else "not_run" if saved is None else "evidence_mismatch"
            )
            item = {"check_id": identifier, "state": "insufficient", "reason": reason}
        checks.append(dict(item))
    for item in artifact(source or "preview").get("operator_scenario_checks") or []:
        if isinstance(item, dict) and item.get("id") not in marked:
            checks.append({"check_id": item.get("id"), "state": "unverified", "reason": "no_expectation_record"})
    spec = _spec(state).get("artifact")
    has_scenario = isinstance(spec, dict) and spec.get("operator_scenario_sha256") is not None
    return {
        "approval": approval,
        "stage": source if has_scenario else None,
        "counts": {name: sum(item["state"] == name for item in checks) for name in _STATES},
        "checks": checks,
        "reason": None if checks else ("not_run" if has_scenario else "no_operator_scenario"),
    }


def public(value: Any) -> dict[str, Any] | None:
    """Rebuild the status projection from IDs and fixed codes only."""
    if not isinstance(value, dict) or not isinstance(value.get("checks"), list):
        return None

    def code(item: Any, allowed: Any) -> str | None:
        return item if isinstance(item, str) and item in allowed else None

    checks = []
    for item in value["checks"]:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("check_id"), str)
            or not _CHECK_ID_RE.fullmatch(item["check_id"])
            or code(item.get("state"), _STATES) is None
        ):
            return None
        checks.append(
            {
                "check_id": item["check_id"],
                "state": item["state"],
                "reason": code(item.get("reason"), _REASONS),
                **{
                    channel: item[channel] for channel in _CHANNELS if code(item.get(channel), _RESULTS)
                },
            }
        )
    return {
        "approval": code(value.get("approval"), _APPROVALS),
        "stage": code(value.get("stage"), {"preview", "verify"}),
        "counts": {name: sum(item["state"] == name for item in checks) for name in _STATES},
        "checks": checks,
        "reason": code(value.get("reason"), _REASONS),
        "confirmed_assumes": CONFIRMED_ASSUMES,
    }


def report_lines(state: dict[str, Any]) -> list[str]:
    """Write counts only: a model reviews the report and must not see scenario check IDs.

    A run without marked checks gets no section, so this feature leaves its report as it was.
    """
    if _spec_plan(state) is None:
        return []
    counts = report(state)["counts"]
    return [
        "",
        "## Independent expectations",
        "",
        "- External scenario checks: " + ", ".join(f"{name} {counts[name]}" for name in _STATES),
        "- Confirmed means that a person approved the expected result before implementation began and "
        "that the check reported matching values. It assumes that the candidate does not tamper with the "
        "check, because both run in the same container as the same user. It does not prove that the "
        "expectation itself is right.",
    ]
