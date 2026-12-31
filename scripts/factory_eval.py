#!/usr/bin/env python3
"""Score local Factory evaluation observations against a fixed synthetic corpus."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path, PurePosixPath
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CASES = ROOT / "tests" / "fixtures" / "factory_evaluation_cases.json"
DEFAULT_CASES_RELPATH = "tests/fixtures/factory_evaluation_cases.json"
MAX_DOCUMENT_BYTES = 4 * 1024 * 1024
MAX_CASES = 100
MAX_ATTEMPTS = 10
_FORBIDDEN_PATH_CHARS = set('<>:"\\|?*')
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_FULL_COMMIT_RE = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z")
_CASE_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
_CHECK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,79}\Z")
_RETRY_REASONS = {"environment_recovered", "independent_evidence_added", "review_feedback_applied"}
_WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{number}" for prefix in ("COM", "LPT") for number in "123456789¹²³"
}


class EvaluationError(ValueError):
    """Raised when an evaluation fixture or observation violates its schema."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise EvaluationError("JSON contains a duplicate object key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> None:
    raise EvaluationError("JSON contains a non-finite number")


def _read_json_bytes(path: Path) -> bytes:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise EvaluationError("Could not read evaluation input") from exc
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise EvaluationError("Evaluation input exceeds the size limit")
    return raw


def _decode_json(raw: bytes) -> Any:
    try:
        value = json.loads(
            raw.decode("utf-8", "strict"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
        # A lone surrogate escape parses, but no report or hash can encode it.
        json.dumps(value, ensure_ascii=False).encode("utf-8")
        return value
    except EvaluationError:
        raise
    except RecursionError as exc:
        raise EvaluationError("The input JSON is nested too deeply") from exc
    except ValueError as exc:  # Also an integer above Python's digit limit.
        raise EvaluationError("Evaluation input is not valid UTF-8 JSON") from exc


def _load_json(path: Path) -> Any:
    return _decode_json(_read_json_bytes(path))


def _corpus_bytes_and_identity(
    cases_path: Path,
    source_commit: str | None,
) -> tuple[bytes, dict[str, Any]]:
    if source_commit is None:
        raw = _read_json_bytes(cases_path)
        is_default = cases_path.resolve() == DEFAULT_CASES.resolve()
        return raw, {
            "pinned": False,
            "source_commit": None,
            "fixture_path": DEFAULT_CASES_RELPATH if is_default else "custom --cases input",
            "fixture_sha256": hashlib.sha256(raw).hexdigest(),
        }

    if not _FULL_COMMIT_RE.fullmatch(source_commit):
        raise EvaluationError("--source-commit must be a full 40- or 64-character commit ID")
    try:
        default_path = DEFAULT_CASES.resolve(strict=True)
        requested_path = cases_path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise EvaluationError("Could not resolve the default evaluation corpus") from exc
    if requested_path != default_path:
        raise EvaluationError("--source-commit can pin only the default evaluation corpus")

    git_environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    try:
        resolved = subprocess.run(
            [
                "git", "--no-replace-objects", "-C", str(ROOT),
                "rev-parse", "--verify", f"{source_commit}^{{commit}}",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=10,
            env=git_environment,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise EvaluationError("Git is required to verify --source-commit") from exc
    commit = resolved.stdout.decode("ascii", "ignore").strip().lower()
    if resolved.returncode != 0 or commit != source_commit.lower():
        raise EvaluationError("--source-commit does not resolve to the supplied full commit ID")

    try:
        blob = subprocess.run(
            [
                "git", "--no-replace-objects", "-C", str(ROOT), "cat-file", "blob",
                f"{commit}:{DEFAULT_CASES_RELPATH}",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=10,
            env=git_environment,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise EvaluationError("Git is required to read the pinned evaluation corpus") from exc
    if blob.returncode != 0:
        raise EvaluationError("Pinned commit does not contain the default evaluation corpus")
    if len(blob.stdout) > MAX_DOCUMENT_BYTES:
        raise EvaluationError("Pinned evaluation corpus exceeds the size limit")

    working_bytes = _read_json_bytes(default_path)
    if working_bytes != blob.stdout:
        raise EvaluationError("Working evaluation corpus does not match the pinned commit blob")
    return blob.stdout, {
        "pinned": True,
        "source_commit": commit,
        "fixture_path": DEFAULT_CASES_RELPATH,
        "fixture_sha256": hashlib.sha256(blob.stdout).hexdigest(),
    }


def _text(value: Any, label: str, *, maximum: int = 200) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise EvaluationError(f"Invalid {label}")
    return value


def _safe_repo_path(value: Any) -> str:
    path = _text(value, "fixture path", maximum=1_024)
    if path.startswith("/") or "\\" in path:
        raise EvaluationError("Fixture path must be repository-relative POSIX text")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise EvaluationError("Fixture path contains an unsafe component")
    for component in parts:
        if (
            any(char in _FORBIDDEN_PATH_CHARS or ord(char) < 32 for char in component)
            or component.endswith((" ", "."))
            or unicodedata.normalize("NFC", component).casefold().split(".", 1)[0].upper()
            in _WINDOWS_DEVICES
        ):
            raise EvaluationError("Fixture path is not Windows-compatible")
    parsed = PurePosixPath(path)
    if parsed.is_absolute():
        raise EvaluationError("Fixture path must be relative")
    return path


def _string_list(value: Any, label: str, *, limit: int = 256) -> list[str]:
    if not isinstance(value, list) or len(value) > limit:
        raise EvaluationError(f"Invalid {label}")
    result = [_text(item, label, maximum=80) for item in value]
    if len(result) != len(set(result)):
        raise EvaluationError(f"Duplicate value in {label}")
    return result


def validate_corpus(document: Any) -> dict[str, Any]:
    if not isinstance(document, dict) or document.get("schema_version") != 1:
        raise EvaluationError("Unsupported evaluation corpus")
    corpus_id = _text(document.get("corpus_id"), "corpus ID", maximum=100)
    cases = document.get("cases")
    if not isinstance(cases, list) or not cases or len(cases) > MAX_CASES:
        raise EvaluationError("Evaluation corpus must contain 1 to 100 cases")
    seen_cases: set[str] = set()
    checked_cases: list[dict[str, Any]] = []
    for case in cases:
        if not isinstance(case, dict):
            raise EvaluationError("Invalid evaluation case")
        case_id = _text(case.get("case_id"), "case ID", maximum=64)
        if not _CASE_ID_RE.fullmatch(case_id) or case_id in seen_cases:
            raise EvaluationError("Evaluation case IDs must be unique lowercase identifiers")
        seen_cases.add(case_id)
        change_type = case.get("change_type")
        if change_type not in {"modify", "add", "delete", "multi_file"}:
            raise EvaluationError("Unsupported fixed code-change type")
        changes = case.get("changes")
        if not isinstance(changes, list) or not changes or len(changes) > 32:
            raise EvaluationError("Evaluation case must contain bounded code changes")
        changed_paths: dict[str, str] = {}
        for change in changes:
            if not isinstance(change, dict) or set(change) != {"path", "before", "after"}:
                raise EvaluationError("Invalid fixed code change")
            path = _safe_repo_path(change["path"])
            key = unicodedata.normalize("NFC", path).casefold()
            if key in changed_paths:
                raise EvaluationError("Fixture changes contain a case or Unicode path collision")
            changed_paths[key] = path
            before, after = change["before"], change["after"]
            if before is not None and not isinstance(before, str):
                raise EvaluationError("Invalid base file content")
            if after is not None and not isinstance(after, str):
                raise EvaluationError("Invalid expected file content")
            if before == after:
                raise EvaluationError("Fixed code change must change the file tree")
            if before is None and after is None:
                raise EvaluationError("Fixed code change cannot add and remove the same absent file")
        if change_type == "modify" and (
            len(changes) != 1 or changes[0]["before"] is None or changes[0]["after"] is None
        ):
            raise EvaluationError("A modify case must change exactly one existing file")
        if change_type == "add" and (
            len(changes) != 1 or changes[0]["before"] is not None or changes[0]["after"] is None
        ):
            raise EvaluationError("An add case must add exactly one file")
        if change_type == "delete" and (
            len(changes) != 1 or changes[0]["before"] is None or changes[0]["after"] is not None
        ):
            raise EvaluationError("A delete case must remove exactly one file")
        if change_type == "multi_file" and len(changes) < 2:
            raise EvaluationError("A multi-file case must change at least two files")

        expected = case.get("expected_attempts")
        fixtures = case.get("fixture_attempts")
        if not isinstance(expected, list) or not expected or len(expected) > MAX_ATTEMPTS:
            raise EvaluationError("Evaluation case has no bounded expected attempt sequence")
        if not isinstance(fixtures, list) or len(fixtures) != len(expected):
            raise EvaluationError("Fixture attempts must match the expected sequence")
        checked_expected: list[dict[str, Any]] = []
        previous_blocked_digests: set[str] = set()
        previous_verdict: str | None = None
        for index, row in enumerate(expected, start=1):
            if (
                not isinstance(row, dict)
                or set(row) != {
                    "attempt", "verdict", "required_check_ids", "blocking_check_ids",
                    "artifact_digest", "retry_reason",
                }
                or row.get("attempt") != index
            ):
                raise EvaluationError("Expected attempt numbers must be sequential")
            verdict = row.get("verdict")
            if verdict not in {"PASS", "BLOCK"}:
                raise EvaluationError("Invalid expected verdict")
            required = _string_list(row.get("required_check_ids"), "required check ID")
            if not required or any(not _CHECK_ID_RE.fullmatch(item) for item in required):
                raise EvaluationError("Each expected attempt requires explicit independent check IDs")
            blocking = _string_list(row.get("blocking_check_ids"), "blocking check ID")
            if any(item not in required for item in blocking):
                raise EvaluationError("Blocking check IDs must be required checks")
            if verdict == "BLOCK" and not blocking:
                raise EvaluationError("A BLOCK attempt requires a deterministic blocking check ID")
            digest = row.get("artifact_digest")
            if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
                raise EvaluationError("Expected artifact digest is invalid")
            retry_reason = row.get("retry_reason")
            if index == 1 or previous_verdict != "BLOCK":
                if retry_reason is not None:
                    raise EvaluationError("Only an attempt after BLOCK may carry a retry reason")
            else:
                if retry_reason not in _RETRY_REASONS or digest in previous_blocked_digests:
                    raise EvaluationError("Retry must use a new artifact digest and fixed reason")
            if verdict == "BLOCK":
                previous_blocked_digests.add(digest)
            previous_verdict = verdict
            checked_expected.append(
                {
                    "attempt": index,
                    "verdict": verdict,
                    "required_check_ids": required,
                    "blocking_check_ids": blocking,
                    "artifact_digest": digest,
                    "retry_reason": retry_reason,
                }
            )
        checked_fixtures = []
        seen_reviewers: set[str] = set()
        for index, row in enumerate(fixtures, start=1):
            if (
                not isinstance(row, dict)
                or set(row) != {
                    "attempt", "verdict", "reviewer_session_id", "artifact_digest",
                    "retry_reason", "checks",
                }
                or row.get("attempt") != index
            ):
                raise EvaluationError("Fixture attempt numbers must match expected attempts")
            if row.get("verdict") not in {"PASS", "BLOCK"}:
                raise EvaluationError("Invalid fixture verdict")
            reviewer = _text(row.get("reviewer_session_id"), "fixture reviewer session", maximum=128)
            if reviewer in seen_reviewers:
                raise EvaluationError("Fixture retry must use a new reviewer session")
            seen_reviewers.add(reviewer)
            digest = row.get("artifact_digest")
            if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
                raise EvaluationError("Invalid fixture artifact digest")
            fixture_retry_reason = row.get("retry_reason")
            if fixture_retry_reason is not None and fixture_retry_reason not in _RETRY_REASONS:
                raise EvaluationError("Invalid fixture retry reason")
            checks = _validate_checks(row.get("checks"))
            checked_fixtures.append(
                {
                    "attempt": index,
                    "verdict": row.get("verdict"),
                    "reviewer_session_id": reviewer,
                    "artifact_digest": digest,
                    "retry_reason": fixture_retry_reason,
                    "checks": checks,
                }
            )
        checked_cases.append(
            {
                "case_id": case_id,
                "change_type": change_type,
                "changes": changes,
                "expected_attempts": checked_expected,
                "fixture_attempts": checked_fixtures,
            }
        )
    return {"schema_version": 1, "corpus_id": corpus_id, "cases": checked_cases}


def _validate_checks(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > 256:
        raise EvaluationError("Invalid check results")
    checks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for check in value:
        if not isinstance(check, dict) or set(check) != {"id", "passed"}:
            raise EvaluationError("Invalid check result")
        identifier = _text(check["id"], "check ID", maximum=80)
        if not _CHECK_ID_RE.fullmatch(identifier) or identifier in seen or type(check["passed"]) is not bool:
            raise EvaluationError("Check IDs must be unique and each result must be Boolean")
        seen.add(identifier)
        checks.append({"id": identifier, "passed": check["passed"]})
    return checks


def _score_case(case: dict[str, Any], attempts: list[dict[str, Any]]) -> dict[str, Any]:
    expected_attempts = case["expected_attempts"]
    result_rows: list[dict[str, Any]] = []
    possible = 0
    earned = 0
    blocked_digests: set[str] = set()
    previous_block_session: str | None = None
    previous_verdict: str | None = None
    for index, expected in enumerate(expected_attempts):
        actual = attempts[index] if index < len(attempts) else None
        applicable = [
            "attempt_number_matches",
            "verdict_matches",
            "required_check_ids_present",
            "required_check_outcomes_match",
            "retry_reason_matches",
        ]
        if previous_verdict == "BLOCK":
            applicable.extend(["artifact_changed_after_block", "reviewer_session_changed"])
        checks_by_id = {item["id"]: item["passed"] for item in actual["checks"]} if actual else {}
        attempt_number_matches = actual is not None and actual["attempt"] == expected["attempt"]
        verdict_matches = actual is not None and actual["verdict"] == expected["verdict"]
        required_present = actual is not None and set(expected["required_check_ids"]).issubset(checks_by_id)
        if expected["verdict"] == "PASS":
            check_outcomes_match = required_present and all(
                checks_by_id[identifier] is True for identifier in expected["required_check_ids"]
            )
        else:
            check_outcomes_match = required_present and all(
                checks_by_id.get(identifier) is False for identifier in expected["blocking_check_ids"]
            )
        changed_after_block = True
        retry_reason_matches = actual is not None and actual["retry_reason"] == expected["retry_reason"]
        reviewer_session_changed = True
        if previous_verdict == "BLOCK":
            changed_after_block = actual is not None and actual["artifact_digest"] not in blocked_digests
            reviewer_session_changed = actual is not None and actual["reviewer_session_id"] != previous_block_session
        values = {
            "attempt_number_matches": attempt_number_matches,
            "verdict_matches": verdict_matches,
            "required_check_ids_present": required_present,
            "required_check_outcomes_match": check_outcomes_match,
            "artifact_changed_after_block": changed_after_block,
            "retry_reason_matches": retry_reason_matches,
            "reviewer_session_changed": reviewer_session_changed,
        }
        attempt_earned = sum(bool(values[name]) for name in applicable)
        attempt_possible = len(applicable)
        earned += attempt_earned
        possible += attempt_possible
        result_rows.append(
            {
                "attempt": expected["attempt"],
                "expected_verdict": expected["verdict"],
                "observed_verdict": actual["verdict"] if actual else None,
                "checks": {name: values[name] for name in applicable},
                "score": {"earned": attempt_earned, "possible": attempt_possible},
            }
        )
        if actual is not None and actual["verdict"] == "BLOCK":
            blocked_digests.add(actual["artifact_digest"])
            previous_block_session = actual["reviewer_session_id"]
        previous_verdict = expected["verdict"]
    attempt_count_matches = len(attempts) == len(expected_attempts)
    earned += int(attempt_count_matches)
    possible += 1
    return {
        "case_id": case["case_id"],
        "change_type": case["change_type"],
        "attempt_count_matches": attempt_count_matches,
        "attempts": result_rows,
        "score": {"earned": earned, "possible": possible},
    }


def _summarize(cases: list[dict[str, Any]]) -> dict[str, int | float]:
    earned = sum(case["score"]["earned"] for case in cases)
    possible = sum(case["score"]["possible"] for case in cases)
    return {
        "earned": earned,
        "possible": possible,
        "percent": round(100 * earned / possible, 2) if possible else 0.0,
    }


def _verdict_outcomes(cases: list[dict[str, Any]]) -> dict[str, int]:
    """Count review outcomes apart from the procedural score.

    The combined score also counts attempt numbers, IDs and sessions, so a
    reviewer that never blocks still scores high. A missing attempt is not a
    detection.
    """
    rows = [row for case in cases for row in case["attempts"]]
    expected_blocks = [row for row in rows if row["expected_verdict"] == "BLOCK"]
    expected_passes = [row for row in rows if row["expected_verdict"] == "PASS"]
    detected = sum(row["observed_verdict"] == "BLOCK" for row in expected_blocks)
    return {
        "defects": len(expected_blocks),
        "defects_detected": detected,
        "defects_missed": len(expected_blocks) - detected,
        "controls": len(expected_passes),
        "false_blocks": sum(row["observed_verdict"] == "BLOCK" for row in expected_passes),
        "attempts_not_observed": sum(row["observed_verdict"] is None for row in rows),
    }


def _only(value: dict[str, Any], fields: set[str], label: str) -> None:
    """Refuse fields this format cannot report, such as a second model or a cost."""
    if set(value) - fields:
        raise EvaluationError(f"{label} contains fields that this format would drop")


def _fixture_scores(corpus: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        _score_case(case, case["fixture_attempts"])
        for case in corpus["cases"]
    ]


def _model_observations(document: Any, corpus: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(document, dict) or document.get("schema_version") != 1:
        raise EvaluationError("Unsupported model observation document")
    if document.get("source_kind") != "model_observation":
        raise EvaluationError("Submitted results must identify as model_observation")
    _only(document, {"schema_version", "source_kind", "run_id", "provider", "model", "cases"}, "Model observation")
    for name in ("run_id", "provider", "model"):
        _text(document.get(name), f"model observation {name}")
    cases = document.get("cases")
    if not isinstance(cases, list) or len(cases) != len(corpus["cases"]):
        raise EvaluationError("Model observations must include every evaluation case")
    actual_by_id: dict[str, list[dict[str, Any]]] = {}
    for row in cases:
        if not isinstance(row, dict):
            raise EvaluationError("Invalid model observation case")
        _only(row, {"case_id", "attempts"}, "Model observation case")
        case_id = _text(row.get("case_id"), "model observation case ID", maximum=64)
        if case_id in actual_by_id:
            raise EvaluationError("Duplicate model observation case")
        attempts = row.get("attempts")
        if not isinstance(attempts, list) or len(attempts) > MAX_ATTEMPTS:
            raise EvaluationError("Invalid model observation attempts")
        checked_attempts = []
        for expected_number, attempt in enumerate(attempts, start=1):
            if not isinstance(attempt, dict) or type(attempt.get("attempt")) is not int:
                raise EvaluationError("Invalid model observation attempt")
            _only(attempt, {"attempt", "verdict", "artifact_digest", "retry_reason", "reviewer_session_id",
                            "checks"}, "Model observation attempt")
            if attempt.get("verdict") not in ("PASS", "BLOCK"):
                raise EvaluationError("Invalid model observation verdict")
            digest = attempt.get("artifact_digest")
            if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
                raise EvaluationError("Invalid model observation artifact digest")
            retry_reason = attempt.get("retry_reason")
            if retry_reason is not None and retry_reason not in _RETRY_REASONS:
                raise EvaluationError("Invalid model observation retry reason")
            session = _text(attempt.get("reviewer_session_id"), "model reviewer session", maximum=128)
            checked_attempts.append(
                {
                    "attempt": attempt["attempt"],
                    "verdict": attempt["verdict"],
                    "artifact_digest": digest,
                    "retry_reason": retry_reason,
                    "reviewer_session_id": session,
                    "checks": _validate_checks(attempt.get("checks")),
                }
            )
        actual_by_id[case_id] = checked_attempts
    if set(actual_by_id) != {case["case_id"] for case in corpus["cases"]}:
        raise EvaluationError("Model observations do not match the fixed corpus")
    return [_score_case(case, actual_by_id[case["case_id"]]) for case in corpus["cases"]]


def evaluate(corpus_document: Any, observation_document: Any | None = None) -> dict[str, Any]:
    corpus = validate_corpus(corpus_document)
    fixture = _fixture_scores(corpus)
    result: dict[str, Any] = {
        "schema_version": 1,
        "corpus_id": corpus["corpus_id"],
        "fixture_baseline": {
            "evidence_source": "fixture",
            "source_verified": True,
            "cases": fixture,
            "score": _summarize(fixture),
            "verdict_outcomes": _verdict_outcomes(fixture),
        },
        "model_observation": {
            "evidence_source": "model_observation",
            "status": "not_supplied",
            "source_verified": False,
            "cases": [],
            "score": None,
            "verdict_outcomes": None,
        },
    }
    if observation_document is not None:
        observed = _model_observations(observation_document, corpus)
        result["model_observation"] = {
            "evidence_source": "model_observation",
            "status": "scored_self_reported_input",
            "source_verified": False,
            "cases": observed,
            "score": _summarize(observed),
            "verdict_outcomes": _verdict_outcomes(observed),
        }
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument(
        "--source-commit",
        help="pin the default corpus to a full local Git commit and verify its exact blob bytes",
    )
    parser.add_argument("--observations", type=Path)
    parser.add_argument("--output", type=Path, help="write the JSON report to this local path")
    args = parser.parse_args(argv)
    try:
        corpus_bytes, corpus_identity = _corpus_bytes_and_identity(
            args.cases, args.source_commit
        )
        corpus = _decode_json(corpus_bytes)
        observations = _load_json(args.observations) if args.observations is not None else None
        report = evaluate(corpus, observations)
        report["corpus_identity"] = corpus_identity
        output = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.output is None:
            sys.stdout.write(output)
        else:
            args.output.write_text(output, encoding="utf-8")
    except (EvaluationError, OSError, ValueError, TypeError) as exc:
        print(f"factory_eval: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.dont_write_bytecode = True  # scoped self-host refuses __pycache__
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "factory"))
    from factory import check_python

    check_python()
    raise SystemExit(main())
