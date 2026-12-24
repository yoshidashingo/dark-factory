"""Per-condition acceptance evidence.

The operator declares the conditions in a check's public contract, and the
reviewed specification binds them to requirements. A check may only report a
declared condition ID with one of two fixed states. Everything else it prints is
discarded, so check output can neither add a condition nor publish text.

This display never changes whether a check or a review passes. The check and the
candidate run in one container as one user, so a confirmed condition assumes that
the candidate does not tamper with the check.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable

MAX_CONDITIONS_PER_CHECK = 16
MAX_CONDITIONS_PER_RECIPE = 40
MAX_CONDITION_TEXT = 200
MARKER_PREFIX = "factory-condition:"
CONFIRMED_ASSUMES = "candidate_does_not_tamper_with_check"

_TEXT_FIELDS = ("given", "when", "observe", "then")
_ID_RE = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*\Z")
_CHECK_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_REQ_ID_RE = re.compile(r"REQ-[0-9]{3}\Z")
_AC_ID_RE = re.compile(r"AC-[0-9]{3}\Z")
_DIGEST_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_REPORTED = frozenset({"match", "mismatch"})
_NOT_REPORTED = frozenset(
    {"not_observed", "conflicting_observation", "check_not_run", "check_incomplete", "output_unusable"}
)
_IDENTITY_REASONS = (
    ("condition_plan_sha256", "condition_version_mismatch"),
    ("run_id", "run_mismatch"),
    ("candidate_commit", "candidate_version_mismatch"),
    ("snapshot_digest", "candidate_version_mismatch"),
    ("recipe_digest", "recipe_version_mismatch"),
)
_REASONS = (
    _NOT_REPORTED
    | {reason for _field, reason in _IDENTITY_REASONS}
    | {"recipe_not_configured", "no_declared_condition", "no_approved_criterion"}
)
_VERDICTS = frozenset({"PASS", "BLOCK"})


class ConditionError(ValueError):
    """A condition declaration or mapping is invalid."""


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def normalize(value: Any, label: str, text: Callable[..., str]) -> list[dict[str, str]]:
    """Validate the conditions of one public acceptance contract."""
    from .state import _VOLATILE_ARTIFACT_KEYS  # Imported late: state modules load this one.

    if not isinstance(value, list) or not 1 <= len(value) <= MAX_CONDITIONS_PER_CHECK:
        raise ConditionError(f"{label} must contain 1 to {MAX_CONDITIONS_PER_CHECK} conditions")
    result: list[dict[str, str]] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict) or set(item) != {"id", *_TEXT_FIELDS}:
            raise ConditionError(f"{label}[{index}] must contain exactly id, given, when, observe, and then")
        identifier = text(item["id"], f"{label}[{index}].id", max_length=64)
        if not _ID_RE.fullmatch(identifier) or any(row["id"] == identifier for row in result):
            raise ConditionError(f"{label}[{index}].id must be a unique stable condition ID")
        if identifier in _VOLATILE_ARTIFACT_KEYS:
            # Observations are saved by condition ID; the stable digest would skip this one.
            raise ConditionError(f"{label}[{index}].id is reserved")
        result.append(
            {
                "id": identifier,
                **{
                    field: text(item[field], f"{label}[{index}].{field}", max_length=MAX_CONDITION_TEXT)
                    for field in _TEXT_FIELDS
                },
            }
        )
    return result


def of_check(check: Any) -> list[dict[str, str]]:
    contract = check.get("acceptance_contract") if isinstance(check, dict) else None
    return (contract.get("conditions") or []) if isinstance(contract, dict) else []


def declared(recipe: Any) -> list[dict[str, str]]:
    """List every condition of a normalized recipe with its check ID."""
    checks = recipe.get("checks", []) if isinstance(recipe, dict) else []
    return [{"check_id": check["id"], **item} for check in checks for item in of_check(check)]


# Observations -----------------------------------------------------------------


def _reported(line: str, identifiers: list[str]) -> tuple[str, str] | None:
    for identifier in identifiers:
        for state in _REPORTED:
            if line == f"{MARKER_PREFIX}{identifier}:{state}":
                return identifier, state
    return None


def observe(result: dict[str, Any], stdout: str | None, identifiers: list[str]) -> dict[str, str]:
    """Reduce one check's output to a fixed state for each declared condition."""
    if result.get("timed_out") is not False:
        return dict.fromkeys(identifiers, "check_incomplete")
    if type(result.get("returncode")) is not int:
        return dict.fromkeys(identifiers, "check_not_run")
    if stdout is None:
        return dict.fromkeys(identifiers, "output_unusable")
    observed: dict[str, str] = dict.fromkeys(identifiers, "not_observed")
    for line in stdout.split("\n"):
        if MARKER_PREFIX not in line:
            continue
        found = _reported(line, identifiers)
        if found is None:
            # Injected or unterminated output can hide a real marker, so nothing here is reliable.
            return dict.fromkeys(identifiers, "output_unusable")
        identifier, state = found
        observed[identifier] = state if observed[identifier] == "not_observed" else "conflicting_observation"
    return observed


def without_observations(stdout: str, identifiers: list[str]) -> str:
    """Drop only recognized lines, so the existing diagnostic marker still works."""
    return "\n".join(line for line in stdout.split("\n") if _reported(line, identifiers) is None)


# Binding to the approved specification ----------------------------------------


def references(recipe: Any) -> list[str]:
    return [f"{item['check_id']}:{item['id']}" for item in declared(recipe)]


def build_plan(recipe: Any, criteria: list[dict[str, Any]], mapping: dict[str, list[str]]) -> dict[str, Any]:
    """Freeze the declared conditions with the criteria that the candidate mapped to them.

    A condition without a criterion is kept and shown as unverified.
    """
    known = set(references(recipe))
    linked: dict[str, list[dict[str, str]]] = {reference: [] for reference in known}
    for criterion in criteria:
        requested = mapping.get(criterion["id"], [])
        if (
            not isinstance(requested, list)
            or any(not isinstance(item, str) or item not in known for item in requested)
            or len(set(requested)) != len(requested)
            or any(item.split(":", 1)[0] not in criterion["check_ids"] for item in requested)
        ):
            raise ConditionError("Acceptance criterion names a condition that its mapped checks do not declare")
        for reference in requested:
            linked[reference].append(
                {"criterion_id": criterion["id"], "requirement_id": criterion["requirement_id"]}
            )
    conditions = [
        {**item, "criteria": linked[f"{item['check_id']}:{item['id']}"]} for item in declared(recipe)
    ]
    return {"schema_version": 1, "conditions": conditions, "sha256": _digest(conditions)}


def plan_matches(spec: dict[str, Any], recipe: Any) -> bool:
    """Check that a specification froze exactly the operator's declared conditions."""
    plan = spec.get("condition_plan")
    if not _valid_plan(plan):
        return False
    criteria = {item["id"]: item for item in spec["criteria"]}
    return (
        [{key: value for key, value in item.items() if key != "criteria"} for item in plan["conditions"]]
        == declared(recipe)
        and all(
            link["criterion_id"] in criteria
            and criteria[link["criterion_id"]]["requirement_id"] == link["requirement_id"]
            and item["check_id"] in criteria[link["criterion_id"]]["check_ids"]
            for item in plan["conditions"]
            for link in item["criteria"]
        )
    )


def _valid_plan(plan: Any) -> bool:
    return (
        isinstance(plan, dict)
        and set(plan) == {"schema_version", "conditions", "sha256"}
        and plan["schema_version"] == 1
        and isinstance(plan["conditions"], list)
        and bool(plan["conditions"])
        and plan["sha256"] == _digest(plan["conditions"])
    )


def attach(
    rows: list[dict[str, Any]], raw_results: list[Any], spec: dict[str, Any], identity: dict[str, str]
) -> None:
    """Save the fixed states on the check rows, which are kept for blocked runs too."""
    plan = spec.get("condition_plan")
    if not isinstance(plan, dict):
        return
    raw_by_id = {item.get("id"): item for item in raw_results if isinstance(item, dict)}
    row_by_id = {row["id"]: row for row in rows}
    for check_id in dict.fromkeys(item["check_id"] for item in plan["conditions"]):
        row = row_by_id.get(f"test:{check_id}")
        if row is None:
            continue
        reported = raw_by_id.get(check_id, {}).get("condition_observations")
        observations = {}
        for item in plan["conditions"]:
            if item["check_id"] == check_id:
                state = reported.get(item["id"]) if isinstance(reported, dict) else None
                allowed = isinstance(state, str) and state in _REPORTED | _NOT_REPORTED
                observations[item["id"]] = state if allowed else "not_observed"
        row["condition_evidence"] = {
            **identity,
            "condition_plan_sha256": plan["sha256"],
            "observations": observations,
        }


def observations(artifact: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Return the IDs and fixed states of a verification artifact for its reviewer."""
    return {
        row["id"].removeprefix("test:"): dict(row["condition_evidence"]["observations"])
        for row in artifact.get("deterministic_checks") or []
        if isinstance(row, dict) and isinstance(row.get("condition_evidence"), dict)
    }


# Display ----------------------------------------------------------------------


def _artifact(state: dict[str, Any], stage: str) -> dict[str, Any] | None:
    record = state.get("stages", {}).get(stage)
    artifact = record.get("artifact") if isinstance(record, dict) else None
    return artifact if isinstance(artifact, dict) else None


def _judge(evidence: Any, condition_id: str, expected: dict[str, Any]) -> tuple[str, str | None]:
    if not isinstance(evidence, dict):
        return "unverified", "not_observed"
    for field, reason in _IDENTITY_REASONS:
        if not isinstance(expected[field], str) or evidence.get(field) != expected[field]:
            return "unverified", reason
    observed = evidence.get("observations")
    state = observed.get(condition_id) if isinstance(observed, dict) else None
    if state == "match":
        return "confirmed", None
    if state == "mismatch":
        return "mismatch", None
    return "unverified", state if isinstance(state, str) and state in _NOT_REPORTED else "not_observed"


def report(state: dict[str, Any]) -> dict[str, Any]:
    """Show, for each approved condition, what the pinned verification observed."""
    spec = _artifact(state, "spec")
    rows: list[dict[str, Any]] = []
    saved = state.get("checks", {}).get("verify")
    check_rows = {
        item["id"]: item for item in (saved if isinstance(saved, list) else [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }

    def checks(identifiers: list[str]) -> list[dict[str, Any]]:
        return [
            {"id": item, "passed": check_rows.get(f"test:{item}", {}).get("passed")}
            for item in identifiers
        ]

    if spec is not None:
        plan = spec.get("condition_plan")
        conditions = plan["conditions"] if _valid_plan(plan) else []
        pinned = _artifact(state, "preview") or {}
        expected = {
            "condition_plan_sha256": plan["sha256"] if conditions else None,
            "run_id": state.get("run_id"),
            "candidate_commit": pinned.get("commit"),
            "snapshot_digest": pinned.get("snapshot_digest"),
            # The specification and the preview must agree on the recipe.
            "recipe_digest": (
                pinned.get("recipe_digest")
                if pinned.get("recipe_digest") == spec.get("recipe_digest")
                else None
            ),
        }
        covered: set[str] = set()
        for item in conditions:
            check_row = check_rows.get(f"test:{item['check_id']}")
            if check_row is None:
                result, reason = "unverified", "check_not_run"
            else:
                result, reason = _judge(check_row.get("condition_evidence"), item["id"], expected)
            for link in item["criteria"] or [None]:
                covered.update([link["criterion_id"]] if link else [])
                rows.append(
                    {
                        "requirement_id": link["requirement_id"] if link else None,
                        "criterion_id": link["criterion_id"] if link else None,
                        "condition_id": item["id"],
                        "checks": checks([item["check_id"]]),
                        "state": result if link else "unverified",
                        "reason": reason if link else "no_approved_criterion",
                    }
                )
        for criterion in spec.get("criteria", []):
            if criterion["id"] not in covered:
                rows.append(
                    {
                        # Old specifications may lack the requirement link.
                        "requirement_id": criterion.get("requirement_id"),
                        "criterion_id": criterion["id"],
                        "condition_id": None,
                        "checks": checks(criterion.get("check_ids") or []),
                        "state": "unverified",
                        "reason": (
                            "recipe_not_configured"
                            if spec.get("recipe_digest", "") is None
                            else "no_declared_condition"
                        ),
                    }
                )
        rows.sort(key=lambda row: (row["criterion_id"] is None, row["criterion_id"] or ""))
    pinned = _artifact(state, "preview") or {}
    review = state.get("reviews", {}).get("verify")
    review = review if isinstance(review, dict) else {}
    return {
        "specification": "approved" if spec is not None else "not_approved",
        "counts": {
            name: sum(row["state"] == name for row in rows) for name in ("confirmed", "mismatch", "unverified")
        },
        "conditions": rows,
        "candidate_commit": pinned.get("commit"),
        "recipe_digest": spec.get("recipe_digest") if spec is not None else None,
        "checks_verdict": review.get("checks_verdict"),
        "reviewer_verdict": review.get("reviewer_verdict"),
    }


def public(value: Any) -> dict[str, Any] | None:
    """Rebuild the status projection from IDs, digests, and fixed codes only."""
    if not isinstance(value, dict) or not isinstance(value.get("conditions"), list):
        return None

    def matching(pattern: re.Pattern[str], item: Any) -> str | None:
        return item if isinstance(item, str) and pattern.fullmatch(item) else None

    rows = []
    for row in value["conditions"]:
        if not isinstance(row, dict) or row.get("state") not in ("confirmed", "mismatch", "unverified"):
            return None
        reason = row.get("reason")
        rows.append(
            {
                "requirement_id": matching(_REQ_ID_RE, row.get("requirement_id")),
                "criterion_id": matching(_AC_ID_RE, row.get("criterion_id")),
                "condition_id": matching(_ID_RE, row.get("condition_id")),
                "checks": [
                    {"id": item["id"], "passed": item["passed"] if type(item.get("passed")) is bool else None}
                    for item in row.get("checks", [])
                    if isinstance(item, dict) and matching(_CHECK_ID_RE, item.get("id"))
                ],
                "state": row["state"],
                "reason": reason if isinstance(reason, str) and reason in _REASONS else None,
            }
        )
    return {
        "specification": "approved" if value.get("specification") == "approved" else "not_approved",
        "counts": {
            name: sum(row["state"] == name for row in rows) for name in ("confirmed", "mismatch", "unverified")
        },
        "conditions": rows,
        **{
            key: matching(_DIGEST_RE, value.get(key)) for key in ("candidate_commit", "recipe_digest")
        },
        **{
            key: value[key] if isinstance(value.get(key), str) and value[key] in _VERDICTS else None
            for key in ("checks_verdict", "reviewer_verdict")
        },
        "confirmed_assumes": CONFIRMED_ASSUMES,
    }


def report_lines(state: dict[str, Any], cell: Callable[[Any], str]) -> list[str]:
    """Write the report section. It contains only the public contract, IDs, and states.

    A run without declared conditions gets no section, so this feature leaves its report as it was.
    """
    plan = (_artifact(state, "spec") or {}).get("condition_plan")
    if not _valid_plan(plan):
        return []
    value = report(state)
    counts = value["counts"]
    lines = [
        "",
        "## Condition evidence",
        "",
        f"- Confirmed: {counts['confirmed']}, mismatch: {counts['mismatch']}, unverified: {counts['unverified']}",
        "- A mapped check that passed does not confirm a condition it did not report.",
        "- Confirmed means that the check reported a match. It assumes that the candidate does not tamper "
        "with the check, because both run in the same container as the same user.",
        "",
        "| Requirement | Criterion | Condition | Check result | State | Reason |",
        "|---|---|---|---|---|---|",
    ]
    results = {True: "PASS", False: "FAIL", None: "not run"}
    for row in value["conditions"]:
        checks = ", ".join(f"{item['id']}: {results[item['passed']]}" for item in row["checks"])
        lines.append(
            "| "
            + " | ".join(
                cell(item if item else "—")
                for item in (
                    row["requirement_id"], row["criterion_id"], row["condition_id"],
                    checks, row["state"], row["reason"],
                )
            )
            + " |"
        )
    lines.extend(["", "| Check | Condition | Observed at | Expected |", "|---|---|---|---|"])
    lines.extend(
        f"| {cell(item['check_id'])} | {cell(item['id'])} | {cell(item['observe'])} | {cell(item['then'])} |"
        for item in plan["conditions"]
    )
    return lines
