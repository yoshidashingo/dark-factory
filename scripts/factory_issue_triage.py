#!/usr/bin/env python3
"""Read-only issue triage and local issue-intake operations."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = ROOT / "plugins" / "factory"
_RUN_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
_OBJECT_ID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


def _run_id(value: str) -> str:
    if not _RUN_ID_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("run must be 32 lowercase hexadecimal characters")
    return value


def _body_range(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"([0-9]+):([0-9]+)", value)
    if match is None:
        raise argparse.ArgumentTypeError("body range must use START:END character offsets")
    start, end = (int(part, 10) for part in match.groups())
    if start < 0 or end <= start:
        raise argparse.ArgumentTypeError("body range must have START less than END")
    return start, end


def _comment_id(value: str) -> int:
    try:
        comment_id = int(value, 10)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("comment ID must be a positive integer") from exc
    if not 1 <= comment_id <= 9_223_372_036_854_775_807:
        raise argparse.ArgumentTypeError("comment ID must be a positive integer")
    return comment_id


def _base_revision(value: str) -> str:
    if not _OBJECT_ID_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("base must be a lowercase Git commit ID")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Review one pinned issue and manage local issue-intake evidence."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    triage = commands.add_parser("triage", help="run the read-only worker and independent reviewer pilot")
    triage.add_argument("--repo", required=True, help="target Git repository")
    triage.add_argument("--issue", help="exact issue reference when no bound run is supplied")
    triage.add_argument("--issue-fixture", type=Path, help="offline JSON issue fixture")
    triage.add_argument("--run", type=_run_id, help="bind the decision to one existing run")
    triage.add_argument("--body-range", action="append", type=_body_range, default=None, metavar="START:END")
    triage.add_argument("--hold-truncated", action="store_true", help="record an operator HOLD for a long body")
    triage.add_argument("--comment-id", action="append", type=_comment_id, default=[])
    triage.add_argument("--comments-fixture", type=Path, help="offline fixture for selected comment IDs")
    triage.add_argument("--redecision-after-release", help="fresh review after this saved HOLD release ID")
    triage.add_argument("--allow-model-data", action="store_true", help="explicitly permit local model triage")
    triage.add_argument(
        "--agent-runtime",
        choices=("codex", "claude-code"),
        help="CLI that runs the triage (default: DARK_FACTORY_AGENT_RUNTIME, then codex)",
    )

    release = commands.add_parser("release-hold", help="record an operator release before fresh independent triage")
    release.add_argument("--repo", required=True, help="target Git repository")
    release.add_argument("--run", type=_run_id, required=True)
    release.add_argument("--decision-id", required=True)
    release.add_argument("--actor", required=True)
    release.add_argument("--basis", required=True)

    dependencies = commands.add_parser("dependencies", help="diagnose a local dependency graph fixture")
    dependencies.add_argument("--input", type=Path, required=True, help="JSON with issues and optional completed IDs")

    revalidate = commands.add_parser("revalidate", help="compare a saved run with a local branch")
    revalidate.add_argument("--repo", required=True, help="target Git repository")
    revalidate.add_argument("--run", type=_run_id, required=True)
    revalidate.add_argument("--target-ref", required=True, help="local branch name")
    revalidate.add_argument("--create-run", action="store_true", help="create a new clean run on an advanced branch")

    queue = commands.add_parser("queue", help="manage the local atomic deduplication queue")
    queue_commands = queue.add_subparsers(dest="queue_command", required=True)
    enqueue = queue_commands.add_parser("add", help="enqueue or deduplicate an issue/base")
    enqueue.add_argument("--repo", required=True, help="target Git repository")
    enqueue.add_argument("--issue", required=True, help="repo-qualified owner/repo#number")
    enqueue.add_argument("--base", type=_base_revision, help="fixed base commit (defaults to current HEAD)")
    enqueue.add_argument("--rerun", action="store_true", help="create the next explicit rerun generation")
    enqueue.add_argument("--max-attempts", type=int, default=3)
    listing = queue_commands.add_parser("list", help="list safe local queue metadata")
    listing.add_argument("--repo", required=True, help="target Git repository")
    claim = queue_commands.add_parser("claim", help="claim one item within the parallel width")
    claim.add_argument("--repo", required=True, help="target Git repository")
    claim.add_argument("--parallel-width", type=int, required=True)
    claim.add_argument("--lease-seconds", type=int, default=300)
    finish = queue_commands.add_parser("finish", help="finish a claim using its lease token")
    finish.add_argument("--repo", required=True, help="target Git repository")
    finish.add_argument("--queue-id", required=True)
    finish.add_argument("--lease-token", required=True)
    finish.add_argument("--success", action="store_true")

    return parser


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    sys.path.insert(0, str(PLUGIN_ROOT))
    from factory import issue_intake
    from factory.agents import AgentRuntimeError, create_agents, require_same_agent_runtime
    from factory.sources import Repository, SourceError, read_issue
    from factory.state import StateError, Store

    try:
        if args.command == "dependencies":
            try:
                raw = args.input.read_bytes()
            except OSError as exc:
                raise issue_intake.IssueIntakeError("dependency fixture could not be read") from exc
            if len(raw) > issue_intake.MAX_TRIAGE_CONTEXT_BYTES:
                raise issue_intake.IssueIntakeError("dependency fixture exceeds the input limit")
            try:
                payload = json.loads(raw.decode("utf-8", "strict"))
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise issue_intake.IssueIntakeError("dependency fixture must contain valid JSON") from exc
            if not isinstance(payload, dict) or not isinstance(payload.get("issues"), list):
                raise issue_intake.IssueIntakeError("dependency fixture must contain an issues array")
            result = issue_intake.dependency_plan(
                payload["issues"], completed=payload.get("completed", [])
            )
            _emit({"candidate_check_id": "issue-dependencies", **result})
            return 0

        repo = Repository(args.repo)
        intake_store = issue_intake.IssueIntakeStore(repo.state_dir)
        state_store = Store(repo.state_dir)

        if args.command == "triage":
            if args.redecision_after_release is not None and args.run is None:
                raise issue_intake.IssueIntakeError("HOLD redecision requires a bound --run")
            if args.run is not None:
                state = state_store.load(args.run)
                issue = state.get("issue")
                if not isinstance(issue, dict):
                    raise issue_intake.IssueIntakeError("run has no pinned issue")
                if args.issue is not None or args.issue_fixture is not None:
                    raise issue_intake.IssueIntakeError("bound runs use their immutable issue snapshot")
            else:
                if args.issue is None:
                    parser.error("triage requires --issue when --run is absent")
                issue = read_issue(repo, args.issue, args.issue_fixture)
                issue["source_kind"] = "fixture" if args.issue_fixture is not None else "github_read_only"

            comments = None
            if args.comment_id:
                comments = issue_intake.read_selected_comments(
                    repo,
                    issue,
                    args.comment_id,
                    fixture=args.comments_fixture,
                )
            elif args.comments_fixture is not None:
                raise issue_intake.IssueIntakeError("--comments-fixture requires at least one --comment-id")

            if args.hold_truncated:
                if args.run is not None:
                    result = issue_intake.triage_and_record(
                        intake_store,
                        args.run,
                        issue,
                        agents=None,
                        hold_truncated=True,
                        redecision_after_release_id=args.redecision_after_release,
                    )
                else:
                    result = issue_intake.operator_truncation_hold(issue)
            else:
                if not args.allow_model_data:
                    raise issue_intake.IssueIntakeError("--allow-model-data is required for triage")
                if args.run is not None:
                    require_same_agent_runtime(args.agent_runtime, state)
                agents = create_agents(True, runtime=args.agent_runtime)
                if args.run is None:
                    result = issue_intake.triage_issue(
                        issue,
                        agents,
                        body_ranges=args.body_range,
                        comments=comments,
                    )
                else:
                    result = issue_intake.triage_and_record(
                        intake_store,
                        args.run,
                        issue,
                        agents,
                        body_ranges=args.body_range,
                        comments=comments,
                        redecision_after_release_id=args.redecision_after_release,
                    )
            _emit(result)
            return 0 if result.get("status") in {"reviewed", "operator_hold"} else 2

        if args.command == "release-hold":
            state = state_store.load(args.run)
            issue = state.get("issue")
            if not isinstance(issue, dict):
                raise issue_intake.IssueIntakeError("run has no pinned issue")
            # Same human gate as `factory issue-release`: the operator confirms
            # on the controlling terminal, never through piped standard input.
            from factory import cli as factory_cli

            try:
                factory_cli.confirm_on_terminal(
                    f"release issue HOLD {args.decision_id} for run {args.run}",
                    f"actor: {args.actor}\nbasis: {args.basis}",
                )
            except factory_cli.HumanConfirmationError as exc:
                _emit(
                    {
                        "error": "human_confirmation_required",
                        "message": f"{exc}. No release was saved. Run this command in an interactive terminal "
                        "and type the displayed code.",
                    }
                )
                return 1
            result = intake_store.release_hold(
                args.run,
                state["issue_sha256"],
                args.decision_id,
                args.actor,
                args.basis,
            )
            _emit(result)
            return 0

        if args.command == "revalidate":
            state = state_store.load(args.run)
            if args.create_run:
                result = intake_store.compare_run_revision(
                    repo,
                    args.run,
                    state["revision"],
                    args.target_ref,
                    create_fresh_run=True,
                    old_store=state_store,
                    new_store=state_store,
                )
            else:
                result = issue_intake.revalidate_revision(repo, state["revision"], args.target_ref)
                result["run_id"] = args.run
                result["fresh_run_id"] = None
            _emit(result)
            return 0 if result.get("status") != "unavailable" else 1

        if args.command == "queue":
            repo_key = issue_intake.canonical_repo_key(repo)
            if args.queue_command == "add":
                result = intake_store.enqueue(
                    repo_key,
                    args.issue,
                    args.base or repo.revision,
                    rerun=args.rerun,
                    max_attempts=args.max_attempts,
                )
            elif args.queue_command == "list":
                result = {"items": intake_store.queue_items(repo_key=repo_key)}
            elif args.queue_command == "claim":
                result = {
                    "claim": intake_store.claim_next(
                        parallel_width=args.parallel_width,
                        lease_seconds=args.lease_seconds,
                        repo_key=repo_key,
                    )
                }
            else:
                result = intake_store.finish_queue_item(
                    args.queue_id,
                    args.lease_token,
                    succeeded=args.success,
                )
            _emit(result)
            return 0

        raise issue_intake.IssueIntakeError("unsupported command")
    except AgentRuntimeError as exc:
        _emit({"error": "agent_runtime_unavailable", "message": f"{exc}."})
        return 1
    except issue_intake.IssueInputRequiresOperatorChoice as exc:
        _emit(
            {
                "candidate_check_id": "triage-pilot",
                "schema_version": 1,
                "status": "awaiting_operator_input",
                "required_operator_choice": "additional_bounded_range_or_hold",
                "provenance": exc.metadata,
            }
        )
        return 2
    except (issue_intake.IssueIntakeError, SourceError, StateError, OSError, RuntimeError, ValueError) as exc:
        _emit({"error": str(exc) if isinstance(exc, issue_intake.IssueIntakeError) else "operation_unavailable"})
        return 1


if __name__ == "__main__":
    sys.dont_write_bytecode = True  # scoped self-host refuses __pycache__
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "factory"))
    from factory import check_python

    check_python()
    raise SystemExit(main())
