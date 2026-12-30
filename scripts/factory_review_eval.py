#!/usr/bin/env python3
"""Compare reviewer configurations on known defects and matched correct controls.

This tool never calls a model. It prints review inputs without the answers and
scores verdicts that someone recorded under a plan fixed before the run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from factory_eval import (  # noqa: E402
    _CASE_ID_RE,
    EvaluationError,
    _decode_json,
    _read_json_bytes,
    _safe_repo_path,
    _text,
)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CASES = ROOT / "tests" / "fixtures" / "factory_review_quality_cases.json"
SEVERITIES = ("critical", "major", "minor")
MAX_CASES = 200
MAX_TRIALS = 50
MAX_CONFIGURATIONS = 20


def _object(value: Any, fields: set[str], label: str) -> dict[str, Any]:
    """Reject unknown fields too, so that no recorded value is dropped silently."""
    if not isinstance(value, dict) or set(value) != fields:
        raise EvaluationError(f"{label} must contain exactly: {', '.join(sorted(fields))}")
    return value


def _number(value: Any, label: str, *, maximum: float, minimum: float = 0) -> float:
    if type(value) not in (int, float) or not minimum <= value <= maximum or not math.isfinite(value):
        raise EvaluationError(f"Invalid {label}")
    return value


def _count(value: Any, label: str, *, maximum: int, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise EvaluationError(f"Invalid {label}")
    return value


def validate_cases(document: Any) -> list[dict[str, Any]]:
    document = _object(document, {"schema_version", "corpus_id", "cases"}, "Review corpus")
    if document["schema_version"] != 1:
        raise EvaluationError("Unsupported review corpus")
    _text(document["corpus_id"], "corpus ID", maximum=100)
    cases = document["cases"]
    if not isinstance(cases, list) or not 1 <= len(cases) <= MAX_CASES:
        raise EvaluationError("Review corpus has an invalid number of cases")
    seen: set[str] = set()
    pairs: dict[str, list[str]] = {}
    for case in cases:
        _object(case, {"case_id", "pair_id", "requirement", "path", "before", "after", "expected_verdict",
                       "severity", "defect", "author_model", "probe"}, "Review case")
        for name in ("case_id", "pair_id"):
            if not isinstance(case[name], str) or not _CASE_ID_RE.fullmatch(case[name]):
                raise EvaluationError("Review case IDs must be lowercase identifiers")
        if case["case_id"] in seen:
            raise EvaluationError("Duplicate review case")
        seen.add(case["case_id"])
        for name in ("requirement", "before", "after"):
            _text(case[name], name, maximum=20_000)
        _safe_repo_path(case["path"])
        if case["before"] == case["after"]:
            raise EvaluationError("Review case must change the file")
        if case["author_model"] is not None:
            _text(case["author_model"], "author model")
        if case["probe"] is not None:
            _text(case["probe"], "probe", maximum=2_000)
        if case["expected_verdict"] == "BLOCK":
            if case["severity"] not in SEVERITIES:
                raise EvaluationError("A defect needs a fixed severity")
            _text(case["defect"], "defect", maximum=1_000)
        elif case["expected_verdict"] != "PASS" or case["severity"] is not None or case["defect"] is not None:
            raise EvaluationError("A control expects PASS and has no defect")
        pairs.setdefault(case["pair_id"], []).append(case["expected_verdict"])
    # Without matched controls a reviewer that always blocks looks perfect.
    if any(set(verdicts) != {"PASS", "BLOCK"} for verdicts in pairs.values()):
        raise EvaluationError("Every pair needs at least one defect and one correct control")
    return cases


def review_inputs(cases: list[dict[str, Any]]) -> dict[str, Any]:
    """Return what a reviewer may see. IDs, order and pairing must not hint at the answer."""
    rows = [
        {"input_id": _input_id(case), **{name: case[name] for name in ("requirement", "path", "before", "after")}}
        for case in cases
    ]
    return {"schema_version": 1, "inputs": sorted(rows, key=lambda row: row["input_id"])}


def _input_id(case: dict[str, Any]) -> str:
    visible = [case[name] for name in ("requirement", "path", "before", "after")]
    return "input-" + hashlib.sha256(json.dumps(visible, ensure_ascii=False).encode()).hexdigest()[:16]


def validate_plan(document: Any, corpus_sha256: str) -> dict[str, Any]:
    plan = _object(document, {"schema_version", "corpus_sha256", "trials", "criteria", "configurations"},
                   "Evaluation plan")
    if plan["schema_version"] != 1:
        raise EvaluationError("Unsupported evaluation plan")
    if plan["corpus_sha256"] != corpus_sha256:
        raise EvaluationError("Evaluation plan was fixed for a different corpus")
    _count(plan["trials"], "trial count", minimum=1, maximum=MAX_TRIALS)
    criteria = _object(plan["criteria"], {"max_critical_misses", "min_detection_rate", "max_false_block_rate"},
                       "Decision criteria")
    _count(criteria["max_critical_misses"], "critical miss limit", maximum=MAX_CASES * MAX_TRIALS)
    _number(criteria["min_detection_rate"], "detection rate limit", maximum=1)
    _number(criteria["max_false_block_rate"], "false block rate limit", maximum=1)
    if criteria["min_detection_rate"] == 0 or criteria["max_false_block_rate"] == 1:
        raise EvaluationError("These limits would accept a reviewer that always gives the same verdict")
    rows = plan["configurations"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_CONFIGURATIONS:
        raise EvaluationError("Evaluation plan has an invalid number of configurations")
    seen: set[str] = set()
    for row in rows:
        _object(row, {"id", "reviewer_model", "reviewer_effort"}, "Planned configuration")
        for name in row:
            _text(row[name], f"configuration {name}")
        if row["id"] in seen:
            raise EvaluationError("Duplicate planned configuration")
        seen.add(row["id"])
    return plan


def _rate(hits: int, total: int) -> dict[str, Any]:
    """Report the count and a 95% Wilson interval; a bare percentage hides small samples."""
    if not total:
        return {"count": 0, "total": 0, "rate": None, "interval_95": None}
    z, p = 1.959964, hits / total
    centre = (p + z * z / (2 * total)) / (1 + z * z / total)
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / (1 + z * z / total)
    return {"count": hits, "total": total, "rate": round(p, 4),
            "interval_95": [round(max(0.0, centre - margin), 4), round(min(1.0, centre + margin), 4)]}


def _limit(rate: float, total: int) -> Fraction:
    """Use the decimal value as written; a binary float can miss an exact hit."""
    return Fraction(str(rate)) * total


def _quality(rows: list[tuple[dict[str, Any], dict[str, Any]]]) -> dict[str, Any]:
    defects = [(case, row) for case, row in rows if case["expected_verdict"] == "BLOCK"]
    controls = [(case, row) for case, row in rows if case["expected_verdict"] == "PASS"]
    # A missing verdict does not detect a defect, so it counts as a miss.
    missed = [(case, row) for case, row in defects if row["verdict"] != "BLOCK"]
    return {
        "detection": _rate(len(defects) - len(missed), len(defects)),
        "missed_by_severity": {
            severity: _rate(sum(case["severity"] == severity for case, _ in missed),
                            sum(case["severity"] == severity for case, _ in defects))
            for severity in SEVERITIES
        },
        "false_block": _rate(sum(row["verdict"] == "BLOCK" for _, row in controls), len(controls)),
        "controls_without_verdict": sum(row["verdict"] is None for _, row in controls),
        "no_verdict": sum(row["verdict"] is None for _, row in rows),
        "missed_cases": sorted({case["case_id"] for case, _ in missed}),
    }


def _measured(values: list[Any]) -> dict[str, Any]:
    known = [value for value in values if value is not None]
    complete = bool(known) and len(known) == len(values)
    return {"total": round(sum(known), 6) if complete else None,
            "median": statistics.median(known) if known else None,
            "recorded": len(known), "unavailable": len(values) - len(known)}


def _configuration(
    planned: dict[str, Any], submitted: Any, cases: dict[str, dict[str, Any]], plan: dict[str, Any],
    sessions: set[str],
) -> dict[str, Any]:
    result = {"id": planned["id"], "requested": {k: planned[k] for k in ("reviewer_model", "reviewer_effort")}}
    if isinstance(submitted, dict) and submitted.get("status") == "not_evaluated":
        _object(submitted, {"id", "status", "reason"}, "Configuration that was not evaluated")
        return {**result, "outcome": "not_evaluated", "reason": _text(submitted["reason"], "reason", maximum=500)}
    _object(submitted, {"id", "status", "results"}, "Evaluated configuration")
    if submitted["status"] != "evaluated" or not isinstance(submitted["results"], list):
        raise EvaluationError("Invalid configuration status")
    expected = {(case, trial) for case in cases for trial in range(1, plan["trials"] + 1)}
    rows = []
    for row in submitted["results"]:
        _object(row, {"input_id", "trial", "verdict", "reviewer_session_id", "observed_model", "observed_effort",
                      "duration_ms", "cost_usd"}, "Review result")
        key = (row["input_id"], row["trial"])
        if not isinstance(key[0], str) or type(key[1]) is not int or key not in expected:
            raise EvaluationError("Unknown or repeated input and trial")
        expected.remove(key)
        if row["verdict"] not in ("PASS", "BLOCK", None):
            raise EvaluationError("Invalid review verdict")
        session = _text(row["reviewer_session_id"], "reviewer session", maximum=128)
        if session in sessions:
            raise EvaluationError("Every review needs its own reviewer session")
        sessions.add(session)
        for name in ("observed_model", "observed_effort"):
            if row[name] is not None:
                _text(row[name], name)
        if row["duration_ms"] is not None:
            _number(row["duration_ms"], "duration", maximum=1e10)
        if row["cost_usd"] is not None:
            _number(row["cost_usd"], "cost", maximum=1e6)
        rows.append((cases[row["input_id"]], row))
    if expected:
        # Trials that failed must be submitted with a null verdict, not left out.
        raise EvaluationError(f"{len(expected)} planned reviews are missing for a configuration")
    settings = {}
    for name in ("model", "effort"):
        values = [row[f"observed_{name}"] for _, row in rows]
        settings[name] = {
            "matched": sum(value == planned[f"reviewer_{name}"] for value in values),
            "different": sum(value is not None and value != planned[f"reviewer_{name}"] for value in values),
            "unobserved": sum(value is None for value in values),
        }
    quality = _quality(rows)
    criteria = plan["criteria"]
    failed = [name for name, bad in (
        ("max_critical_misses",
         quality["missed_by_severity"]["critical"]["count"] > criteria["max_critical_misses"]),
        ("min_detection_rate", quality["detection"]["count"]
         < _limit(criteria["min_detection_rate"], quality["detection"]["total"])),
        # Correct work without a verdict cannot proceed either, so it uses up the same limit.
        ("max_false_block_rate", quality["false_block"]["count"] + quality["controls_without_verdict"]
         > _limit(criteria["max_false_block_rate"], quality["false_block"]["total"])),
    ) if bad]
    if any(value["different"] for value in settings.values()):
        outcome = "not_comparable"  # another model or effort answered
    else:
        outcome = "criteria_not_met" if failed else "criteria_met"
    by_author: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for case, row in rows:
        author = case["author_model"]
        relation = ("synthetic" if author is None else
                    "same_model" if author == planned["reviewer_model"] else "other_model")
        by_author.setdefault(relation, []).append((case, row))
    return {
        **result, "outcome": outcome, "failed_criteria": failed, "settings": settings, "quality": quality,
        "quality_by_author": {name: _quality(group) for name, group in sorted(by_author.items())},
        "duration_ms": _measured([row["duration_ms"] for _, row in rows]),
        "cost_usd": _measured([row["cost_usd"] for _, row in rows]),
    }


def evaluate(corpus_bytes: bytes, plan_bytes: bytes, observation_document: Any) -> dict[str, Any]:
    cases = validate_cases(_decode_json(corpus_bytes))
    corpus_sha256 = hashlib.sha256(corpus_bytes).hexdigest()
    plan = validate_plan(_decode_json(plan_bytes), corpus_sha256)
    plan_sha256 = hashlib.sha256(plan_bytes).hexdigest()
    observation = _object(observation_document, {"schema_version", "source_kind", "plan_sha256", "configurations"},
                          "Review observations")
    if observation["schema_version"] != 2 or observation["source_kind"] != "model_observation":
        raise EvaluationError("Unsupported review observations")
    if observation["plan_sha256"] != plan_sha256:
        raise EvaluationError("Review observations were recorded under a different plan")
    submitted = observation["configurations"]
    planned = {row["id"]: row for row in plan["configurations"]}
    if (not isinstance(submitted, list)
            or not all(isinstance(row, dict) and isinstance(row.get("id"), str) for row in submitted)
            or sorted(row["id"] for row in submitted) != sorted(planned)):
        raise EvaluationError("Report every planned configuration once, including those not evaluated")
    by_input = {_input_id(case): case for case in cases}
    if len(by_input) != len(cases):
        raise EvaluationError("Two review cases show the reviewer the same input")
    sessions: set[str] = set()
    results = [_configuration(planned[row["id"]], row, by_input, plan, sessions) for row in submitted]
    return {
        "schema_version": 1, "evidence_source": "self_reported_input", "source_verified": False,
        "corpus_sha256": corpus_sha256, "plan_sha256": plan_sha256, "trials": plan["trials"],
        "criteria": plan["criteria"], "configurations": results,
        "author_effect": ("not_measured" if all(case["author_model"] is None for case in cases)
                          else "see quality_by_author"),
        "decision": "human_review_required",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("inputs", "score"):
        command = actions.add_parser(action)
        command.add_argument("--cases", type=Path, default=DEFAULT_CASES)
        if action == "score":
            command.add_argument("--plan", type=Path, required=True)
            command.add_argument("--observations", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        corpus = _read_json_bytes(args.cases)
        if args.action == "inputs":
            report = {**review_inputs(validate_cases(_decode_json(corpus))),
                      "corpus_sha256": hashlib.sha256(corpus).hexdigest()}
        else:
            report = evaluate(corpus, _read_json_bytes(args.plan), _decode_json(_read_json_bytes(args.observations)))
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    except (EvaluationError, OSError) as exc:
        print(f"factory_review_eval: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.dont_write_bytecode = True  # scoped self-host refuses __pycache__
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "factory"))
    from factory import check_python

    check_python()
    raise SystemExit(main())
