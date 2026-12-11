"""Command line interface for the local factory workflow."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable

from .agents import CodexAgents
from . import sources
from .preview import load_recipe, safe_check_metadata, safe_diagnostic_fields
from .sources import Repository
from .state import FAILURE_CLASS_CODES, MAX_REVIEW_CHECK_IDS, STAGES


_RUN_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
_OBJECT_ID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_EDGE_ID_RE = re.compile(r"edge:[0-9a-f]{24}\Z")
_STATUS_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
_STATUS_CHECK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,79}\Z")
_STAGE_INDEX = {stage: index for index, stage in enumerate(STAGES)}
_MAX_QUERY_EDGES_PER_HIT = 50
_STOP_REASONS = {
    "independent_review_or_deterministic_gate_blocked": "review_blocked",
    "stage_failed; inspect bounded checks and persisted attempt history": "stage_failed",
    "issue is not bound": "issue_required",
    "operator-authored preview recipe is required": "recipe_required",
    "waiting for this stage and its independent review": "stage_pending",
}
_VERIFICATION_RECOVERY_REASONS = {
    "candidate_revision_required": "candidate_regression",
    "retry_environment": "temporary_environment_failure",
    "unknown": "insufficient_verification_evidence",
}
_VERIFICATION_RECOVERY_ACTIONS = {
    "candidate_revision_required": (
        "Start a fresh run with --recover-from <RUN_ID> and --allow-model-data; "
        "the new run starts with fresh approvals."
    ),
    "retry_environment": (
        "Run factory stage verify --repo <PATH> --run <RUN_ID> --allow-model-data; "
        "the approved candidate, snapshot, recipe, and image remain pinned."
    ),
    "unknown": "Review the saved verification evidence before choosing a retry or a fresh run.",
}


def _run_id(value: str) -> str:
    if not _RUN_ID_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("run must be 32 lowercase hexadecimal characters")
    return value


def _port(value: str) -> int:
    try:
        port = int(value, 10)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("port must be an integer from 0 through 65535") from exc
    if not 0 <= port <= 65_535:
        raise argparse.ArgumentTypeError("port must be an integer from 0 through 65535")
    return port


def _add_consent(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--allow-model-data",
        action="store_true",
        required=True,
        help="explicitly permit sending bounded stage data to the configured model",
    )


def _add_repo(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", required=True, help="target Git repository")


def _add_run(parser: argparse.ArgumentParser, *, required: bool = True) -> None:
    parser.add_argument("--run", type=_run_id, required=required, help="32-character run ID")


def _add_start_run(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--run", type=_run_id, help="32-character run ID to resume")
    group.add_argument(
        "--recover-from",
        type=_run_id,
        metavar="RUN_ID",
        help="create a fresh run linked to a run whose verification requires recovery",
    )


def _add_recipe(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--recipe",
        type=Path,
        help="operator-authored preview recipe JSON stored outside the target repository",
    )


def _add_self_host_grant(parser: argparse.ArgumentParser, *, required: bool = False) -> None:
    parser.add_argument(
        "--self-host-grant",
        type=Path,
        required=required,
        metavar="ABS",
        help="explicit external self-host grant JSON (absolute path)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="factory", description="Run a local, gated factory workflow.")
    commands = parser.add_subparsers(dest="command", required=True)

    start = commands.add_parser("start", help="create or resume a run")
    _add_repo(start)
    _add_start_run(start)
    start.add_argument("--issue", help="exact issue reference to bind after analysis")
    start.add_argument("--issue-fixture", type=Path, help="local JSON issue fixture")
    _add_recipe(start)
    _add_self_host_grant(start)
    start.add_argument("--through", choices=STAGES, help="run through this stage (inclusive)")
    _add_consent(start)

    stage = commands.add_parser("stage", help="run one stage directly on a gated run")
    stage.add_argument("phase", choices=STAGES)
    _add_repo(stage)
    _add_run(stage, required=False)
    _add_recipe(stage)
    _add_self_host_grant(stage)
    _add_consent(stage)

    issue = commands.add_parser("issue", help="bind one issue and resume the workflow")
    _add_repo(issue)
    _add_run(issue)
    issue.add_argument("--issue", required=True, help="exact issue reference")
    issue.add_argument("--issue-fixture", type=Path, help="local JSON issue fixture")
    _add_recipe(issue)
    _add_self_host_grant(issue)
    issue.add_argument("--through", choices=STAGES, help="resume through this stage (inclusive)")
    issue.add_argument(
        "--allow-model-data",
        action="store_true",
        help="explicitly permit sending bounded stage data to the configured model",
    )

    status = commands.add_parser("status", help="show safe run status")
    _add_repo(status)
    _add_run(status)

    graph = commands.add_parser("graph", help="query or export a run's pinned source graph")
    graph_commands = graph.add_subparsers(dest="graph_command", required=True)
    query = graph_commands.add_parser("query", help="find files and evidence edges")
    query.add_argument("term")
    _add_repo(query)
    _add_run(query)
    export = graph_commands.add_parser("export", help="export reviewed graph metadata as JSON")
    _add_repo(export)
    _add_run(export)

    serve = commands.add_parser("serve", help="serve a verified local review preview")
    _add_repo(serve)
    _add_run(serve)
    _add_recipe(serve)
    _add_self_host_grant(serve)
    serve.add_argument("--port", type=_port, default=0, help="loopback port (0 chooses an ephemeral port)")

    self_host = commands.add_parser("self-host", help="inspect the verified self-host runner")
    self_host_commands = self_host.add_subparsers(dest="self_host_command", required=True)
    self_host_commands.add_parser("identity", help="show the current runner fingerprint")
    receipt = self_host_commands.add_parser("receipt", help="verify a completed scoped run")
    _add_repo(receipt)
    _add_run(receipt)
    _add_self_host_grant(receipt, required=True)
    receipt.add_argument(
        "--recipe",
        type=Path,
        required=True,
        help="operator-authored pinned preview recipe JSON",
    )

    return parser


def _default_factory_factory(
    repo: Repository,
    agents: CodexAgents,
    recipe: dict[str, Any] | None,
    *,
    self_host: Any | None = None,
):
    # Lazy import keeps help and argument validation independent of the workflow
    # implementation and also makes the factory dependency directly injectable.
    from .workflow import Factory

    return Factory(repo, agents, recipe=recipe, self_host=self_host)


def _preflight_issue(repo: Repository, reference: str, fixture: Path | None) -> None:
    """Reject malformed issue references and fixtures before run state changes."""
    if fixture is not None:
        # This is a local bounded read. The workflow repeats validation while
        # binding, so a changed fixture still fails closed at the mutation point.
        sources.read_issue(repo, reference, fixture)
        return
    origin = sources._github_origin(repo)
    sources._parse_issue_reference(reference, origin)
    if origin is None:
        raise sources.SourceError("Live issue lookup requires a GitHub origin")


def _load_inputs(
    args: argparse.Namespace, *, preflight_issue: bool = True
) -> tuple[Repository, dict[str, Any] | None]:
    repo = Repository(args.repo)
    recipe = load_recipe(args.recipe, repo.root) if getattr(args, "recipe", None) else None
    if getattr(args, "issue", None) and preflight_issue:
        _preflight_issue(repo, args.issue, getattr(args, "issue_fixture", None))
    elif getattr(args, "issue_fixture", None) and not getattr(args, "issue", None):
        raise ValueError("--issue-fixture requires --issue")
    return repo, recipe


def _factory(
    args: argparse.Namespace,
    repo: Repository,
    recipe: dict[str, Any] | None,
    factory_factory: Callable[..., Any] | None,
    self_host: Any | None = None,
) -> Any:
    builder = factory_factory or _default_factory_factory
    agents = CodexAgents(bool(getattr(args, "allow_model_data", False)))
    if self_host is None:
        # Keep the established injectable factory ABI for ordinary runs.
        return builder(repo, agents, recipe)
    return builder(repo, agents, recipe, self_host=self_host)


def _load_scoped_inputs(args: argparse.Namespace) -> tuple[Repository, dict[str, Any], Any]:
    """Load and validate scoped inputs before any run or issue mutation."""
    grant_path = getattr(args, "self_host_grant", None)
    if not isinstance(grant_path, Path) or not grant_path.is_absolute():
        raise ValueError("--self-host-grant must be an absolute path")
    if getattr(args, "recipe", None) is None:
        raise ValueError("--recipe is required with --self-host-grant")
    repo = Repository(args.repo)
    from . import self_host
    from .workflow import validate_self_host_recipe

    grant = self_host.load_grant(grant_path, repo)
    grant.check(repo, repo.revision)
    recipe = load_recipe(args.recipe, repo.root)
    validate_self_host_recipe(recipe, grant)
    reference = getattr(args, "issue", None)
    if reference:
        if reference != grant.issue:
            raise ValueError("Issue reference does not match the self-host grant")
        issue = sources.read_issue(repo, reference, getattr(args, "issue_fixture", None))
        if (
            self_host.issue_reference(issue) != grant.issue
            or self_host.issue_digest(issue, grant.base_revision) != grant.issue_sha256
        ):
            raise ValueError("Approved issue content does not match the self-host grant")
    elif getattr(args, "issue_fixture", None):
        raise ValueError("--issue-fixture requires --issue")
    return repo, recipe, grant


def _receipt_factory(repo: Repository, recipe: dict[str, Any], grant: Any) -> Any:
    from .workflow import Factory

    class _NoModelAgents:
        @staticmethod
        def respond(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("Self-host receipt verification must not invoke model agents")

    return Factory(repo, _NoModelAgents(), recipe=recipe, self_host=grant)


def _safe_issue(issue: Any) -> dict[str, Any] | None:
    if not isinstance(issue, dict):
        return None
    result: dict[str, Any] = {}
    for key in ("number", "url", "state", "repository"):
        value = issue.get(key)
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            result[key] = value
    return result


def _safe_verification_recovery(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    classification = value.get("classification")
    if (
        not isinstance(classification, str)
        or classification not in _VERIFICATION_RECOVERY_REASONS
        or value.get("reason_code") != _VERIFICATION_RECOVERY_REASONS[classification]
    ):
        return None
    result: dict[str, str] = {
        "classification": classification,
        "reason_code": _VERIFICATION_RECOVERY_REASONS[classification],
        "action": _VERIFICATION_RECOVERY_ACTIONS[classification],
    }
    candidate_commit = value.get("candidate_commit")
    if isinstance(candidate_commit, str) and _OBJECT_ID_RE.fullmatch(candidate_commit):
        result["candidate_commit"] = candidate_commit
    check_id = value.get("check_id")
    if isinstance(check_id, str) and _STATUS_CHECK_ID_RE.fullmatch(check_id):
        result["check_id"] = check_id
    return result


def _safe_recovery(value: Any) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    from_run = value.get("from_run")
    classification = value.get("classification")
    if (
        not isinstance(from_run, str)
        or not _RUN_ID_RE.fullmatch(from_run)
        or not isinstance(classification, str)
        or classification not in _VERIFICATION_RECOVERY_REASONS
        or value.get("reason_code") != _VERIFICATION_RECOVERY_REASONS[classification]
    ):
        return None
    result = {
        "from_run": from_run,
        "classification": classification,
        "reason_code": _VERIFICATION_RECOVERY_REASONS[classification],
    }
    candidate_commit = value.get("candidate_commit")
    if isinstance(candidate_commit, str) and _OBJECT_ID_RE.fullmatch(candidate_commit):
        result["candidate_commit"] = candidate_commit
    else:
        return None
    for key in (
        "verify_artifact_sha256",
        "verify_review_sha256",
        "snapshot_digest",
        "recipe_digest",
    ):
        digest = value.get(key)
        if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
            result[key] = digest
        else:
            return None
    image_id = value.get("image_id")
    if isinstance(image_id, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        result["image_id"] = image_id
    else:
        return None
    return result


def _safe_status(value: Any) -> dict[str, Any]:
    """Whitelist status metadata; never expose artifacts, issue bodies, or excerpts."""
    from .workflow import (
        PUBLIC_REVIEW_REASON_CODES,
        SPEC_RECIPE_APPROVAL_RECOVERY,
        SPEC_RECIPE_APPROVAL_STOP_REASON,
        _canonical_review_reason_code,
    )

    if not isinstance(value, dict):
        raise ValueError("Factory returned invalid status data")
    summary: dict[str, Any] = {}
    for key in ("run_id", "revision"):
        item = value.get(key)
        if isinstance(item, str):
            summary[key] = item
    revision = value.get("revision")
    if isinstance(revision, str) and not _OBJECT_ID_RE.fullmatch(revision):
        summary.pop("revision", None)
    if "issue" in value:
        summary["issue"] = _safe_issue(value.get("issue"))
    branch = value.get("branch")
    if isinstance(branch, dict):
        safe_branch: dict[str, str] = {}
        name = branch.get("name")
        commit = branch.get("commit")
        if isinstance(name, str) and re.fullmatch(r"factory/[0-9a-f]{32}", name):
            safe_branch["name"] = name
        if isinstance(commit, str) and _OBJECT_ID_RE.fullmatch(commit):
            safe_branch["commit"] = commit
            summary["commit"] = commit
        summary["branch"] = safe_branch or None
    elif isinstance(branch, str) and re.fullmatch(r"factory/[0-9a-f]{32}", branch):
        summary["branch"] = {"name": branch}
    elif "branch" in value and branch is None:
        summary["branch"] = None
    commit = value.get("commit")
    if isinstance(commit, str) and _OBJECT_ID_RE.fullmatch(commit):
        summary["commit"] = commit
    report_path = value.get("report_path")
    if isinstance(report_path, str) and len(report_path) <= 4_096 and not any(ord(char) < 32 for char in report_path):
        summary["report_path"] = report_path
    preview = value.get("preview")
    if isinstance(preview, dict):
        safe_preview = {
            key: preview[key]
            for key in ("health_status", "recipe_digest", "snapshot_digest", "url_state")
            if isinstance(preview.get(key), str) and len(preview[key]) <= 256
        }
        summary["preview"] = safe_preview or None
    elif "preview" in value and preview is None:
        summary["preview"] = None
    stages = value.get("stages")
    if isinstance(stages, dict):
        safe_stages: dict[str, Any] = {}
        stop_gate = None
        raw_checks = value.get("checks")
        emitted_by_stage: dict[str, list[str]] = {}
        if isinstance(raw_checks, dict):
            for check_stage, items in raw_checks.items():
                if check_stage not in STAGES or not isinstance(items, list):
                    continue
                emitted: list[str] = []
                for item in items[:512]:
                    identifier = item.get("id") if isinstance(item, dict) else None
                    if (
                        isinstance(identifier, str)
                        and _STATUS_CHECK_ID_RE.fullmatch(identifier)
                        and identifier not in emitted
                    ):
                        emitted.append(identifier)
                emitted_by_stage[check_stage] = emitted[:MAX_REVIEW_CHECK_IDS]
        for name in STAGES:
            stage = stages.get(name)
            if not isinstance(stage, dict):
                continue
            safe_stage: dict[str, Any] = {}
            status = stage.get("status")
            attempts = stage.get("attempts")
            if isinstance(status, str):
                safe_stage["status"] = status
                if stop_gate is None and status in {"blocked", "failed"}:
                    stop_gate = name
            if isinstance(attempts, int) and not isinstance(attempts, bool):
                safe_stage["attempts"] = attempts
            if status == "failed":
                failure_class = stage.get("failure_class")
                safe_stage["failure_class"] = (
                    failure_class
                    if isinstance(failure_class, str) and failure_class in FAILURE_CLASS_CODES
                    else "unknown"
                )
            review = stage.get("review")
            if isinstance(review, dict):
                safe_review: dict[str, Any] = {}
                verdict = review.get("verdict")
                session_id = review.get("session_id")
                if isinstance(verdict, str) and verdict in {"PASS", "BLOCK"}:
                    safe_review["verdict"] = verdict
                if (
                    isinstance(session_id, str)
                    and 0 < len(session_id) <= 256
                    and not any(ord(char) < 32 for char in session_id)
                ):
                    safe_review["session_id"] = session_id
                reason_code = review.get("reason_code")
                if isinstance(reason_code, str) and reason_code in PUBLIC_REVIEW_REASON_CODES:
                    safe_review["reason_code"] = reason_code
                reviewer_verdict = review.get("reviewer_verdict")
                checks_verdict = review.get("checks_verdict")
                if isinstance(reviewer_verdict, str) and reviewer_verdict in {"PASS", "BLOCK"}:
                    safe_review["reviewer_verdict"] = reviewer_verdict
                if isinstance(checks_verdict, str) and checks_verdict in {"PASS", "BLOCK"}:
                    safe_review["checks_verdict"] = checks_verdict
                expected_source = None
                if (
                    isinstance(reviewer_verdict, str)
                    and reviewer_verdict in {"PASS", "BLOCK"}
                    and isinstance(checks_verdict, str)
                    and checks_verdict in {"PASS", "BLOCK"}
                ):
                    if reviewer_verdict == "BLOCK" and checks_verdict == "BLOCK":
                        expected_source = "both"
                    elif reviewer_verdict == "BLOCK":
                        expected_source = "reviewer_only"
                    elif checks_verdict == "BLOCK":
                        expected_source = "deterministic_only"
                    else:
                        expected_source = "none"
                if expected_source is not None and review.get("stop_source") == expected_source:
                    safe_review["stop_source"] = expected_source
                for key in ("feedback_ids", "failed_check_ids"):
                    identifiers = review.get(key)
                    if isinstance(identifiers, list):
                        identifier_pattern = (
                            _STATUS_CHECK_ID_RE
                            if key == "failed_check_ids"
                            or (
                                key == "feedback_ids"
                                and review.get("reviewer_verdict") == "PASS"
                                and review.get("checks_verdict") == "BLOCK"
                            )
                            else _STATUS_ID_RE
                        )
                        safe_identifiers = [
                            identifier
                            for identifier in identifiers[:10]
                            if isinstance(identifier, str) and identifier_pattern.fullmatch(identifier)
                        ]
                        if safe_identifiers:
                            safe_review[key] = safe_identifiers
                if safe_review:
                    safe_stage["review"] = safe_review
            history = stage.get("history")
            if isinstance(history, list):
                safe_history: list[dict[str, Any]] = []
                for ordinal, entry in enumerate(history, start=1):
                    if not isinstance(entry, dict):
                        continue
                    attempt = entry.get("attempt")
                    attempt_status = entry.get("status")
                    if (
                        not isinstance(attempt, int)
                        or isinstance(attempt, bool)
                        or attempt != ordinal
                        or not isinstance(attempt_status, str)
                        or attempt_status not in {"passed", "failed", "blocked"}
                    ):
                        continue
                    safe_attempt: dict[str, Any] = {
                        "attempt": attempt,
                        "status": attempt_status,
                    }
                    if attempt_status == "failed":
                        failure_class = entry.get("failure_class")
                        safe_attempt["failure_class"] = (
                            failure_class
                            if isinstance(failure_class, str)
                            and failure_class in FAILURE_CLASS_CODES
                            else "unknown"
                        )
                    raw_reviewer = entry.get("reviewer_verdict")
                    raw_checks = entry.get("checks_verdict")
                    raw_source = entry.get("stop_source")
                    reviewer_verdict = (
                        raw_reviewer
                        if isinstance(raw_reviewer, str) and raw_reviewer in {"PASS", "BLOCK"}
                        else "unrecorded"
                    )
                    checks_verdict = (
                        raw_checks
                        if isinstance(raw_checks, str) and raw_checks in {"PASS", "BLOCK"}
                        else "unrecorded"
                    )
                    expected_source = None
                    if reviewer_verdict != "unrecorded" and checks_verdict != "unrecorded":
                        if reviewer_verdict == "BLOCK" and checks_verdict == "BLOCK":
                            expected_source = "both"
                        elif reviewer_verdict == "BLOCK":
                            expected_source = "reviewer_only"
                        elif checks_verdict == "BLOCK":
                            expected_source = "deterministic_only"
                        else:
                            expected_source = "none"
                    if expected_source != raw_source or (
                        (attempt_status == "passed") != (expected_source == "none")
                    ):
                        expected_source = "unrecorded"
                    safe_attempt.update(
                        {
                            "reviewer_verdict": reviewer_verdict,
                            "checks_verdict": checks_verdict,
                            "stop_source": expected_source,
                        }
                    )
                    raw_reason = entry.get("reason_code")
                    if raw_reason == "unrecorded":
                        reason_code = "unrecorded"
                    elif raw_reason == "none" and attempt_status == "passed":
                        reason_code = "none"
                    elif isinstance(raw_reason, str) and raw_reason in PUBLIC_REVIEW_REASON_CODES:
                        reason_code = _canonical_review_reason_code(name, raw_reason) or "unrecorded"
                        if reason_code == "other" and raw_reason == "none":
                            reason_code = "unrecorded"
                    else:
                        reason_code = "unrecorded"
                    safe_attempt["reason_code"] = reason_code

                    raw_feedback = entry.get("feedback_ids")
                    if raw_feedback == "unrecorded":
                        feedback_ids: Any = "unrecorded"
                    elif isinstance(raw_feedback, list):
                        feedback_ids = [
                            item
                            for item in raw_feedback[:256]
                            if isinstance(item, str) and _STATUS_ID_RE.fullmatch(item)
                        ][:10]
                    else:
                        feedback_ids = "unrecorded"
                    safe_attempt["feedback_ids"] = feedback_ids

                    raw_emitted = entry.get("emitted_check_ids")
                    if raw_emitted == "unrecorded":
                        emitted_ids: Any = "unrecorded"
                    elif isinstance(raw_emitted, list):
                        emitted_ids = [
                            item
                            for item in raw_emitted[:512]
                            if isinstance(item, str) and _STATUS_CHECK_ID_RE.fullmatch(item)
                        ][:MAX_REVIEW_CHECK_IDS]
                    elif all(
                        entry.get(key) == "unrecorded"
                        for key in (
                            "reviewer_verdict",
                            "checks_verdict",
                            "stop_source",
                            "reason_code",
                            "feedback_ids",
                            "failed_check_ids",
                        )
                    ):
                        emitted_ids = "unrecorded"
                    else:
                        emitted_ids = list(emitted_by_stage.get(name, []))
                    safe_attempt["emitted_check_ids"] = emitted_ids
                    allowed_ids = set(
                        emitted_ids
                        if isinstance(emitted_ids, list)
                        else emitted_by_stage.get(name, [])
                    )

                    raw_failed = entry.get("failed_check_ids")
                    if raw_failed == "unrecorded":
                        failed_ids: Any = "unrecorded"
                    elif isinstance(raw_failed, list):
                        failed_ids = [
                            item
                            for item in raw_failed[:512]
                            if isinstance(item, str)
                            and _STATUS_CHECK_ID_RE.fullmatch(item)
                            and item in allowed_ids
                        ][:10]
                    else:
                        failed_ids = "unrecorded"
                    safe_attempt["failed_check_ids"] = failed_ids
                    safe_history.append(safe_attempt)
                safe_stage["history"] = safe_history
            if safe_stage:
                safe_stages[name] = safe_stage
        summary["stages"] = safe_stages
        if stop_gate is not None:
            summary["stop_gate"] = stop_gate
    if "stop_gate" in value:
        stop_gate = value.get("stop_gate")
        if isinstance(stop_gate, dict):
            stage = stop_gate.get("stage")
            status = stop_gate.get("status")
            safe_gate: dict[str, str] = {}
            if isinstance(stage, str) and stage in STAGES:
                safe_gate["stage"] = stage
            if isinstance(status, str) and status in {"pending", "running", "passed", "failed", "blocked"}:
                safe_gate["status"] = status
            reason = stop_gate.get("reason")
            if reason == SPEC_RECIPE_APPROVAL_STOP_REASON:
                safe_gate["reason"] = "fresh_spec_approval_required"
                safe_gate["recovery"] = SPEC_RECIPE_APPROVAL_RECOVERY
            else:
                safe_gate["reason"] = (
                    _STOP_REASONS.get(reason, "gate_blocked")
                    if isinstance(reason, str)
                    else "gate_blocked"
                )
            summary["stop_gate"] = safe_gate
        else:
            summary["stop_gate"] = None
    elif "stop_gate" not in summary:
        for name, stage in summary.get("stages", {}).items():
            if stage.get("status") in {"blocked", "failed"}:
                summary["stop_gate"] = {
                    "stage": name,
                    "status": stage["status"],
                    "reason": "review_blocked" if stage["status"] == "blocked" else "stage_failed",
                }
                break
    checks = value.get("checks")
    if isinstance(checks, dict):
        safe_checks: dict[str, list[dict[str, Any]]] = {}
        for stage, items in checks.items():
            if stage not in STAGES or not isinstance(items, list):
                continue
            safe_items = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                safe_item: dict[str, Any] = {
                    key: item[key]
                    for key in ("id", "category", "status", "verdict")
                    if isinstance(item.get(key), str)
                    and len(item[key]) <= 128
                    and (key != "id" or _STATUS_CHECK_ID_RE.fullmatch(item[key]))
                }
                if type(item.get("passed")) is bool:
                    safe_item["passed"] = item["passed"]
                safe_item.update(safe_check_metadata(item))
                safe_item.update(safe_diagnostic_fields(item))
                if safe_item:
                    safe_items.append(safe_item)
            safe_checks[stage] = safe_items
        summary["checks"] = safe_checks
        for stage, safe_stage in summary.get("stages", {}).items():
            review = safe_stage.get("review")
            if not isinstance(review, dict) or "failed_check_ids" in review:
                continue
            failed_check_ids = [
                item["id"]
                for item in safe_checks.get(stage, [])
                if item.get("passed") is False
                and isinstance(item.get("id"), str)
                and _STATUS_CHECK_ID_RE.fullmatch(item["id"])
            ][:10]
            if failed_check_ids:
                review["failed_check_ids"] = failed_check_ids
    if "verification_recovery" in value:
        verification_recovery = _safe_verification_recovery(value.get("verification_recovery"))
        if verification_recovery is not None:
            summary["verification_recovery"] = verification_recovery
    if "recovery" in value:
        recovery = _safe_recovery(value.get("recovery"))
        if recovery is not None:
            summary["recovery"] = recovery
    return summary


def _safe_query(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("Factory returned invalid graph query data")
    result: dict[str, Any] = {}
    for key in ("revision", "term", "omitted_hits"):
        item = value.get(key)
        if isinstance(item, (str, int)) and not isinstance(item, bool):
            result[key] = item
    graph_schema_version = value.get("graph_schema_version")
    if type(graph_schema_version) is int and graph_schema_version in {1, sources.GRAPH_SCHEMA_VERSION}:
        result["graph_schema_version"] = graph_schema_version
    hits = value.get("hits")
    safe_hits: list[dict[str, Any]] = []
    if isinstance(hits, list):
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            node = hit.get("node")
            if not isinstance(node, dict):
                continue
            safe_node = {
                key: node[key]
                for key in ("id", "path", "revision", "blob")
                if isinstance(node.get(key), str)
            }
            safe_edges = []
            edges = hit.get("edges")
            if isinstance(edges, list):
                for edge in edges[:_MAX_QUERY_EDGES_PER_HIT]:
                    if not isinstance(edge, dict):
                        continue
                    evidence = edge.get("evidence")
                    safe_evidence: dict[str, Any] = {}
                    if isinstance(evidence, dict):
                        for key in ("revision", "path", "line"):
                            item = evidence.get(key)
                            if isinstance(item, (str, int)) and not isinstance(item, bool):
                                safe_evidence[key] = item
                        raw_provenance = evidence.get("provenance")
                        provenance = sources.graph_provenance(raw_provenance)
                        if provenance is not None and set(raw_provenance) == {"classification", "method"}:
                            safe_evidence["provenance"] = provenance
                    safe_edges.append(
                        {
                            key: edge[key]
                            for key in ("id", "kind", "source", "target", "revision")
                            if isinstance(edge.get(key), str)
                        }
                        | {"evidence": safe_evidence}
                    )
            safe_hits.append(
                {
                    "node": safe_node,
                    "edges": safe_edges,
                    "omitted_edges": max(0, len(edges) - len(safe_edges)) if isinstance(edges, list) else 0,
                }
            )
    result["hits"] = safe_hits
    result["hit_count"] = len(safe_hits)
    return result


def _valid_graph_export_path(value: Any) -> bool:
    if (
        not isinstance(value, str)
        or len(value) > 4_096
        or not sources._safe_relative_path(value)
        or any(ord(char) < 32 for char in value)
    ):
        return False
    return all(not sources._windows_component_violations(part) for part in value.split("/"))


def _safe_graph_export(value: Any, run_id: str) -> dict[str, Any]:
    """Validate and project a reviewed graph to stable metadata-only JSON."""
    if not isinstance(value, dict) or not _RUN_ID_RE.fullmatch(run_id):
        raise ValueError("Factory returned invalid graph export data")

    graph_schema_version = value.get("schema_version")
    if graph_schema_version is None and "schema_version" not in value:
        graph_schema_version = 1
        expected_keys = {"revision", "nodes", "edges", "summary", "producer"}
    elif type(graph_schema_version) is int and graph_schema_version == sources.GRAPH_SCHEMA_VERSION:
        expected_keys = {"schema_version", "revision", "nodes", "edges", "summary", "producer"}
    else:
        raise ValueError("Factory returned an unsupported graph schema")
    if (
        set(value) != expected_keys
        or value.get("producer") != {"kind": "deterministic_source", "operation": "build_graph"}
    ):
        raise ValueError("Factory returned an invalid reviewed graph artifact")

    revision = value.get("revision")
    summary = value.get("summary")
    nodes = value.get("nodes")
    edges = value.get("edges")
    if not isinstance(revision, str) or not _OBJECT_ID_RE.fullmatch(revision):
        raise ValueError("Factory returned an invalid graph revision")
    if (
        not isinstance(summary, dict)
        or set(summary) != {"node_count", "edge_count", "omitted_edges"}
        or not isinstance(nodes, list)
        or not isinstance(edges, list)
        or len(nodes) > sources.MAX_SOURCE_FILES
        or len(edges) > sources.MAX_GRAPH_EDGES
    ):
        raise ValueError("Factory returned invalid graph counts or collections")
    safe_summary: dict[str, int] = {}
    for key in ("node_count", "edge_count", "omitted_edges"):
        count = summary.get(key)
        if type(count) is not int or not 0 <= count <= 2_147_483_647:
            raise ValueError("Factory returned invalid graph counts")
        safe_summary[key] = count
    if safe_summary["node_count"] != len(nodes) or safe_summary["edge_count"] != len(edges):
        raise ValueError("Factory graph counts do not match the graph collections")

    node_ids: set[str] = set()
    node_paths: set[str] = set()
    safe_nodes: list[dict[str, Any]] = []
    required_node_keys = {"id", "kind", "path", "revision", "blob", "size", "excerpt"}
    for node in nodes:
        if not isinstance(node, dict) or set(node) != required_node_keys:
            raise ValueError("Factory returned an invalid graph node")
        path = node.get("path")
        node_id = node.get("id")
        blob = node.get("blob")
        size = node.get("size")
        excerpt = node.get("excerpt")
        if (
            not _valid_graph_export_path(path)
            or not isinstance(node_id, str)
            or node_id != "file:" + path
            or node.get("kind") != "file"
            or node.get("revision") != revision
            or not isinstance(blob, str)
            or not _OBJECT_ID_RE.fullmatch(blob)
            or type(size) is not int
            or not 0 <= size <= sources.MAX_BLOB_BYTES
            or not isinstance(excerpt, str)
            or len(excerpt) > sources.MAX_EXCERPT_CHARS
            or node_id in node_ids
            or path in node_paths
        ):
            raise ValueError("Factory returned an invalid graph node")
        node_ids.add(node_id)
        node_paths.add(path)
        safe_nodes.append(
            {"id": node_id, "kind": "file", "path": path, "blob": blob, "size": size}
        )

    safe_edges: list[dict[str, Any]] = []
    edge_ids: set[str] = set()
    expected_edge_keys = {"id", "kind", "source", "target", "revision", "evidence"}
    expected_evidence_keys = {"revision", "path", "line", "text"}
    if graph_schema_version == sources.GRAPH_SCHEMA_VERSION:
        expected_evidence_keys.add("provenance")
    for edge in edges:
        if not isinstance(edge, dict) or set(edge) != expected_edge_keys:
            raise ValueError("Factory returned an invalid graph edge")
        evidence = edge.get("evidence")
        if not isinstance(evidence, dict) or set(evidence) != expected_evidence_keys:
            raise ValueError("Factory returned invalid graph evidence")
        source_id = edge.get("source")
        target_id = edge.get("target")
        kind = edge.get("kind")
        evidence_path = evidence.get("path")
        line = evidence.get("line")
        text_value = evidence.get("text")
        if (
            not isinstance(edge.get("id"), str)
            or not _EDGE_ID_RE.fullmatch(edge["id"])
            or edge["id"] in edge_ids
            or not isinstance(kind, str)
            or kind not in {"imports", "tests", "documents"}
            or not isinstance(source_id, str)
            or not isinstance(target_id, str)
            or source_id not in node_ids
            or target_id not in node_ids
            or edge.get("revision") != revision
            or evidence.get("revision") != revision
            or not _valid_graph_export_path(evidence_path)
            or evidence_path != source_id.removeprefix("file:")
            or type(line) is not int
            or line < 1
            or not isinstance(text_value, str)
            or len(text_value) > 500
        ):
            raise ValueError("Factory returned an invalid graph edge")
        safe_evidence: dict[str, Any] = {"revision": revision, "path": evidence_path, "line": line}
        if graph_schema_version == sources.GRAPH_SCHEMA_VERSION:
            raw_provenance = evidence.get("provenance")
            provenance = sources.graph_provenance(raw_provenance)
            if provenance is None or set(raw_provenance) != {"classification", "method"}:
                raise ValueError("Factory returned invalid graph provenance")
            safe_evidence["provenance"] = provenance
        edge_ids.add(edge["id"])
        safe_edges.append(
            {
                "id": edge["id"],
                "kind": kind,
                "source": source_id,
                "target": target_id,
                "revision": revision,
                "evidence": safe_evidence,
            }
        )

    return {
        "schema_version": 1,
        "graph_schema_version": graph_schema_version,
        "run_id": run_id,
        "revision": revision,
        "summary": safe_summary,
        "nodes": safe_nodes,
        "edges": safe_edges,
    }


def _emit(value: Any, stream: Any = None) -> None:
    if stream is None:
        stream = sys.stdout
    print(json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True), file=stream)


def _through_stages(start: str, through: str) -> tuple[str, ...]:
    if _STAGE_INDEX[through] < _STAGE_INDEX[start]:
        return ()
    return STAGES[_STAGE_INDEX[start] : _STAGE_INDEX[through] + 1]


def _stage_summary(factory: Any, run_id: str, stage: str) -> dict[str, Any]:
    status = _safe_status(factory.status(run_id))
    stage_info = status.get("stages", {}).get(stage, {})
    result: dict[str, Any] = {"run_id": run_id, "stage": stage}
    if isinstance(stage_info, dict):
        result.update(stage_info)
    stage_checks = status.get("checks", {}).get(stage)
    if isinstance(stage_checks, list):
        result["checks"] = stage_checks
    if status.get("report_path"):
        result["report_path"] = status["report_path"]
    if status.get("branch"):
        result["branch"] = status["branch"]
    if status.get("commit"):
        result["commit"] = status["commit"]
    if status.get("preview"):
        result["preview"] = status["preview"]
    return result


def _safe_self_host_receipt(value: Any) -> dict[str, Any]:
    """Whitelist evidence fields returned by read-only scoped receipt verification."""
    if not isinstance(value, dict):
        raise ValueError("Factory returned invalid self-host receipt evidence")
    allowed = {
        "schema_version",
        "run_id",
        "base_revision",
        "commit",
        "tree",
        "delta_sha256",
        "scope_sha256",
        "issue_sha256",
        "recipe_sha256",
        "snapshot_sha256",
        "runner_sha256",
        "image_id",
    }
    result: dict[str, Any] = {}
    for key in allowed:
        item = value.get(key)
        if key == "schema_version" and type(item) is int and item == 1:
            result[key] = item
        elif key == "run_id" and isinstance(item, str) and _RUN_ID_RE.fullmatch(item):
            result[key] = item
        elif key in {"base_revision", "commit", "tree"} and isinstance(item, str) and _OBJECT_ID_RE.fullmatch(item):
            result[key] = item
        elif key.endswith("_sha256") and isinstance(item, str) and re.fullmatch(r"[0-9a-f]{64}", item):
            result[key] = item
        elif key == "image_id" and isinstance(item, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", item):
            result[key] = item
    if set(result) != allowed:
        raise ValueError("Factory returned incomplete self-host receipt evidence")
    checks = value.get("verify_checks")
    if not isinstance(checks, list) or not checks or any(
        not isinstance(item, dict)
        or not isinstance(item.get("id"), str)
        or not _STATUS_CHECK_ID_RE.fullmatch(item["id"])
        or item.get("passed") is not True
        for item in checks
    ):
        raise ValueError("Factory returned invalid self-host verification checks")
    result["verify_checks"] = [
        {"id": item["id"], "passed": True} for item in checks
    ]
    return result


def _dispatch(args: argparse.Namespace, factory_factory: Callable[..., Any] | None) -> int:
    run_id: str | None = getattr(args, "run", None)
    current_stage: str | None = args.phase if args.command == "stage" else None
    try:
        if args.command == "self-host":
            from . import self_host

            if args.self_host_command == "identity":
                runner_sha256 = self_host.runner_sha256()
                if not isinstance(runner_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", runner_sha256):
                    raise ValueError("Verified runner fingerprint is invalid")
                _emit({"runner_sha256": runner_sha256})
                return 0
            if args.self_host_command == "receipt":
                repo, recipe, grant = _load_scoped_inputs(args)
                factory = _receipt_factory(repo, recipe, grant)
                _emit({"receipt": _safe_self_host_receipt(factory.self_host_receipt(run_id))})
                return 0
            raise ValueError("Unsupported self-host command")

        if args.command == "stage" and args.phase != "analyze" and run_id is None:
            raise ValueError("--run is required unless stage is analyze")
        if args.command == "issue" and args.through is not None and not args.allow_model_data:
            raise ValueError("--allow-model-data is required when --through is set")
        if args.command == "issue" and args.through is not None and _STAGE_INDEX[args.through] < _STAGE_INDEX["graph"]:
            raise ValueError("--through must be graph or later when resuming an issue-bound run")
        if args.command == "start" and args.issue and args.through is not None and _STAGE_INDEX[args.through] < _STAGE_INDEX["graph"]:
            raise ValueError("--through must be graph or later when binding an issue")
        if args.command == "stage" and args.phase == "preview" and args.recipe is None:
            raise ValueError("--recipe is required for the preview stage")

        scoped_grant = None
        if getattr(args, "self_host_grant", None) is not None:
            repo, recipe, scoped_grant = _load_scoped_inputs(args)
        else:
            repo, recipe = _load_inputs(args)
        if (
            args.command == "start"
            and args.issue
            and _STAGE_INDEX[args.through or "report"] >= _STAGE_INDEX["preview"]
            and recipe is None
        ):
            raise ValueError("--recipe is required when running through preview or later")
        if (
            (args.command == "issue" or (args.command == "start" and args.issue))
            and args.through is not None
            and _STAGE_INDEX[args.through] >= _STAGE_INDEX["preview"]
            and recipe is None
        ):
            raise ValueError("--recipe is required when running through preview or later")
        factory = _factory(args, repo, recipe, factory_factory, self_host=scoped_grant)

        if args.command == "start":
            current_stage = "analyze"
            if run_id is None:
                recovery_from = getattr(args, "recover_from", None)
                if recovery_from is None:
                    run_id = factory.new_run()
                else:
                    run_id = factory.new_run(recovery_from=recovery_from)
                bound_before = False
            else:
                existing_status = factory.status(run_id)
                if not isinstance(existing_status, dict):
                    raise ValueError("Unknown run ID")
                bound_before = existing_status.get("issue") is not None
            through = args.through or ("report" if (args.issue or bound_before) else "graph")
            if (args.issue or bound_before) and _STAGE_INDEX[through] >= _STAGE_INDEX["preview"] and recipe is None:
                raise ValueError("--recipe is required when running through preview or later")
            factory.run_stage(run_id, "analyze")
            state = factory.status(run_id)
            issue_bound = bool(state.get("issue")) if isinstance(state, dict) else False
            if args.issue:
                current_stage = "issue"
                factory.bind_issue(run_id, args.issue, args.issue_fixture)
                issue_bound = True
            if not issue_bound:
                stages = ("graph",) if _STAGE_INDEX[through] >= _STAGE_INDEX["graph"] else ()
                for current_stage in stages:
                    factory.run_stage(run_id, current_stage)

                progress = factory.status(run_id)
                progress_stages = progress.get("stages", {}) if isinstance(progress, dict) else {}
                completed_through = "analyze"
                paused_at = "graph"
                for index, stage_name in enumerate(STAGES):
                    stage_status = progress_stages.get(stage_name, {})
                    if not isinstance(stage_status, dict) or stage_status.get("status") != "passed":
                        paused_at = stage_name
                        break
                    completed_through = stage_name
                    paused_at = STAGES[index + 1] if index + 1 < len(STAGES) else "requirements"
                _emit(
                    {
                        "run_id": run_id,
                        "state": "paused_for_issue",
                        "completed_through": completed_through,
                        "paused_at": paused_at,
                        "status": _safe_status(progress),
                    }
                )
                return 0
            stages = _through_stages("graph", through)
            for current_stage in stages:
                factory.run_stage(run_id, current_stage)
            _emit(
                {
                    "run_id": run_id,
                    "state": "completed_through",
                    "completed_through": stages[-1] if stages else "analyze",
                    "status": _safe_status(factory.status(run_id)),
                }
            )
            return 0

        if args.command == "stage":
            if run_id is None:
                run_id = factory.new_run()
            current_stage = args.phase
            factory.run_stage(run_id, args.phase)
            _emit({"run_id": run_id, "result": _stage_summary(factory, run_id, args.phase)})
            return 0

        if args.command == "issue":
            current_stage = "issue"
            factory.bind_issue(run_id, args.issue, args.issue_fixture)
            if args.through is None:
                _emit(
                    {
                        "run_id": run_id,
                        "state": "issue_bound",
                        "status": _safe_status(factory.status(run_id)),
                    }
                )
                return 0
            stages = _through_stages("graph", args.through)
            for current_stage in stages:
                factory.run_stage(run_id, current_stage)
            _emit(
                {
                    "run_id": run_id,
                    "state": "completed_through",
                    "completed_through": stages[-1] if stages else None,
                    "status": _safe_status(factory.status(run_id)),
                }
            )
            return 0

        if args.command == "status":
            _emit({"run_id": run_id, "status": _safe_status(factory.status(run_id))})
            return 0

        if args.command == "graph" and args.graph_command == "query":
            _emit({"run_id": run_id, "query": _safe_query(factory.query(run_id, args.term))})
            return 0

        if args.command == "graph" and args.graph_command == "export":
            _emit(_safe_graph_export(factory.export_graph(run_id), run_id))
            return 0

        if args.command == "serve":
            result = factory.serve(run_id, port=args.port)
            safe_result: dict[str, Any] = {}
            if isinstance(result, dict):
                for key in ("status", "url", "active_while_command_ran"):
                    value = result.get(key)
                    if isinstance(value, (str, bool)):
                        safe_result[key] = value
            elif isinstance(result, str):
                safe_result["url"] = result
            _emit({"run_id": run_id, "result": safe_result})
            return 0

        raise ValueError("Unsupported command")
    except Exception as exc:
        diagnostic: dict[str, Any] = {
            "error": "operation_failed",
            "error_type": type(exc).__name__,
            "message": "Inspect run status for the gate result and bounded failure_class.",
        }
        if run_id is not None:
            diagnostic["run_id"] = run_id
        if current_stage is not None:
            diagnostic["stage"] = current_stage
        _emit(diagnostic, sys.stderr)
        return 1


def main(
    argv: list[str] | None = None,
    *,
    factory_factory: Callable[..., Any] | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    return _dispatch(args, factory_factory)


if __name__ == "__main__":  # pragma: no cover - exercised by the module launcher
    raise SystemExit(main())
