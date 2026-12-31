#!/usr/bin/env python3
"""Summarize bounded local Factory run status from standard input."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = ROOT / "plugins" / "factory"
MAX_INPUT_BYTES = 4 * 1024 * 1024
MAX_UNKNOWN_RECORDS = 1_000
_RUN_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
_FAILURE_CLASSIFICATIONS = {
    "model_timeout": "transient_model_timeout",
    "response_contract": "response_contract_failure",
    "edit_rejected": "deterministic_refusal",
    "preview_start_failed": "preview_start_failure",
    "unknown_check_id": "deterministic_refusal",
    "unknown": None,
}
_WAIT_REASON_CLASSIFICATIONS = {
    "issue is not bound": "issue_required",
    "operator-authored preview recipe is required": "recipe_required",
    "waiting for this stage and its independent review": "stage_pending",
    "independent_review_or_deterministic_gate_blocked": "review_blocked",
    "stage_failed; inspect bounded checks and persisted attempt history": "stage_failed",
}


class _DuplicateKey(ValueError):
    pass


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise _DuplicateKey
        value[key] = item
    return value


def _reject_constant(_value: str) -> None:
    raise ValueError


def summarize_status(document: Any) -> dict[str, Any]:
    from factory.state import STAGES

    if not isinstance(document, dict):
        raise ValueError("Invalid status document")
    status = document.get("status") if isinstance(document.get("status"), dict) else document
    stages = status.get("stages") if isinstance(status, dict) else None
    if not isinstance(stages, dict):
        raise ValueError("Invalid status document")
    run_id = status.get("run_id")
    if run_id is None:
        run_id = document.get("run_id")
    if run_id is not None and (not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id)):
        run_id = None

    unknown_records: list[dict[str, Any]] = []
    waiting_records: list[dict[str, Any]] = []
    unknown_truncated = False
    stage_results: list[dict[str, Any]] = []

    def unknown(stage_name: str, attempt: int | None, record_type: str) -> None:
        nonlocal unknown_truncated
        if len(unknown_records) < MAX_UNKNOWN_RECORDS:
            unknown_records.append(
                {"stage": stage_name, "attempt": attempt, "record_type": record_type}
            )
        else:
            unknown_truncated = True

    for stage_name in STAGES:
        stage_record = stages.get(stage_name)
        if not isinstance(stage_record, dict):
            stage_results.append(
                {"stage": stage_name, "attempts": 0, "successes": 0, "waiting_classifications": []}
            )
            continue
        reported_attempts = stage_record.get("attempts")
        attempts_value = (
            reported_attempts
            if type(reported_attempts) is int and 0 <= reported_attempts <= 100_000
            else None
        )
        history = stage_record.get("history")
        successes = 0
        stage_waiting: list[str] = []
        if isinstance(history, list) and len(history) <= 100_000:
            attempts = len(history)
            if attempts_value is not None and attempts_value != attempts:
                unknown(stage_name, None, "history_count_mismatch")
            for index, entry in enumerate(history, start=1):
                if not isinstance(entry, dict) or entry.get("attempt") != index:
                    unknown(stage_name, index, "invalid_attempt_record")
                    continue
                result = entry.get("status")
                if result == "passed":
                    successes += 1
                    continue
                if result == "blocked":
                    classification = "review_blocked"
                elif result == "failed":
                    failure_class = entry.get("failure_class")
                    classification = (
                        _FAILURE_CLASSIFICATIONS.get(failure_class)
                        if isinstance(failure_class, str)
                        else None
                    )
                    if classification is None:
                        unknown(stage_name, index, "failure_reason_unknown")
                        continue
                else:
                    unknown(stage_name, index, "attempt_status_unknown")
                    continue
                stage_waiting.append(classification)
                waiting_records.append(
                    {"stage": stage_name, "attempt": index, "classification": classification}
                )
        elif attempts_value is not None:
            attempts = attempts_value
            if stage_record.get("status") == "passed" and attempts > 0:
                # Legacy status without history proves only that its latest stage passed.
                successes = 1
                unknown(stage_name, attempts, "legacy_attempt_history_unavailable")
            elif attempts > 0:
                unknown(stage_name, attempts, "legacy_attempt_history_unavailable")
        else:
            attempts = 0
            if "attempts" in stage_record or "history" in stage_record:
                unknown(stage_name, None, "attempt_count_unknown")

        stage_results.append(
            {
                "stage": stage_name,
                "attempts": attempts,
                "successes": successes,
                "waiting_classifications": list(dict.fromkeys(stage_waiting)),
            }
        )

    stop_gate = status.get("stop_gate")
    if isinstance(stop_gate, dict):
        stop_stage = stop_gate.get("stage")
        stop_status = stop_gate.get("status")
        reason = stop_gate.get("reason")
        if isinstance(stop_stage, str) and stop_stage in STAGES and stop_status == "pending":
            classification = _WAIT_REASON_CLASSIFICATIONS.get(reason) if isinstance(reason, str) else None
            attempts = stages.get(stop_stage, {}).get("attempts") if isinstance(stages.get(stop_stage), dict) else None
            attempt = attempts + 1 if type(attempts) is int and 0 <= attempts < 100_000 else None
            if classification is None:
                unknown(stop_stage, attempt, "waiting_reason_unknown")
            else:
                waiting_records.append(
                    {"stage": stop_stage, "attempt": attempt, "classification": classification}
                )
                stage_item = next((item for item in stage_results if item["stage"] == stop_stage), None)
                if stage_item is not None and classification not in stage_item["waiting_classifications"]:
                    stage_item["waiting_classifications"].append(classification)

    return {
        "candidate_check_id": "run-metrics",
        "metric_scope": "local_candidate_run",
        "production_dora_metrics": False,
        "run_id": run_id,
        "stages": stage_results,
        "waiting_records": waiting_records,
        "unknown_reason_records": unknown_records,
        "unknown_reason_records_truncated": unknown_truncated,
    }


def main() -> int:
    sys.path.insert(0, str(PLUGIN_ROOT))
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    except (OSError, AttributeError):
        raw = b""
    if len(raw) > MAX_INPUT_BYTES:
        sys.stdout.write('{"error":"status_input_too_large"}\n')
        return 1
    try:
        document = json.loads(
            raw.decode("utf-8", "strict"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
        result = summarize_status(document)
    except (UnicodeError, ValueError, json.JSONDecodeError, RecursionError):
        sys.stdout.write('{"error":"invalid_status_json_or_schema"}\n')
        return 1
    sys.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    sys.dont_write_bytecode = True  # scoped self-host refuses __pycache__
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "factory"))
    from factory import check_python

    check_python()
    raise SystemExit(main())
