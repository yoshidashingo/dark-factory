#!/usr/bin/env python3
"""List safe metadata for existing local Factory runs."""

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
_MAX_RUNS = 10_000


def _issue_number(value: str) -> int:
    try:
        number = int(value, 10)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("issue must be a positive integer") from exc
    if not 1 <= number <= 2_147_483_647:
        raise argparse.ArgumentTypeError("issue must be a positive integer")
    return number


def _run_summary(state: Any) -> dict[str, Any] | None:
    if not isinstance(state, dict) or not isinstance(state.get("run_id"), str):
        return None
    run_id = state["run_id"]
    if not _RUN_ID_RE.fullmatch(run_id):
        return None
    issue = state.get("issue")
    issue_number = issue.get("number") if isinstance(issue, dict) else None
    if type(issue_number) is not int or not 1 <= issue_number <= 2_147_483_647:
        issue_number = None
    stages = state.get("stages")
    if not isinstance(stages, dict):
        return None
    from factory.state import STAGES

    current_stage = None
    verdict = "PASS"
    for name in STAGES:
        record = stages.get(name)
        status = record.get("status") if isinstance(record, dict) else None
        if status == "passed":
            continue
        current_stage = name
        verdict = {
            "pending": "WAIT",
            "blocked": "BLOCK",
            "failed": "FAILED",
        }.get(status, "UNKNOWN")
        break
    return {
        "run_id": run_id,
        "issue_number": issue_number,
        "stage": current_stage,
        "verdict": verdict,
    }


def list_runs(
    state_dir: Path,
    *,
    run_id: str | None = None,
    issue: int | None = None,
    stage: str | None = None,
    verdict: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    from factory.state import StateError, Store

    store = Store(state_dir)
    runs_dir = store.runs_dir
    if runs_dir.is_symlink() or not runs_dir.is_dir():
        return [], False
    try:
        names = [run_id] if run_id is not None else sorted(item.name for item in runs_dir.iterdir())
    except OSError:
        return [], False
    truncated = len(names) > _MAX_RUNS
    names = names[:_MAX_RUNS]
    summaries: list[dict[str, Any]] = []
    for name in names:
        if not isinstance(name, str) or not _RUN_ID_RE.fullmatch(name):
            continue
        entry = runs_dir / name
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
            state = store.load(name)
        except (OSError, RuntimeError, StateError, ValueError):
            continue
        summary = _run_summary(state)
        if summary is None:
            continue
        if issue is not None and summary["issue_number"] != issue:
            continue
        if stage is not None and summary["stage"] != stage:
            continue
        if verdict is not None and summary["verdict"] != verdict:
            continue
        summaries.append(summary)
    return summaries, truncated


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="List safe metadata for local Factory runs.")
    parser.add_argument("--repo", required=True, help="repository whose local runs are indexed")
    parser.add_argument("--run", help="filter to one 32-character run ID")
    parser.add_argument("--issue", type=_issue_number, help="filter by issue number")
    parser.add_argument("--stage", help="filter by current workflow stage")
    parser.add_argument("--verdict", choices=("WAIT", "BLOCK", "FAILED", "PASS", "UNKNOWN"))
    args = parser.parse_args(argv)
    if args.run is not None and not _RUN_ID_RE.fullmatch(args.run):
        parser.error("run must be 32 lowercase hexadecimal characters")

    sys.path.insert(0, str(PLUGIN_ROOT))
    from factory.sources import Repository, SourceError
    from factory.state import STAGES

    if args.stage is not None and args.stage not in STAGES:
        parser.error("stage is not a built-in Factory stage")
    try:
        repo = Repository(args.repo)
        runs, truncated = list_runs(
            repo.state_dir,
            run_id=args.run,
            issue=args.issue,
            stage=args.stage,
            verdict=args.verdict,
        )
    except (SourceError, OSError, RuntimeError):
        sys.stdout.write('{"candidate_check_id":"run-index","error":"repository_unavailable","runs":[]}\n')
        return 1
    payload = {"candidate_check_id": "run-index", "runs": runs, "truncated": truncated}
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    sys.dont_write_bytecode = True  # scoped self-host refuses __pycache__
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "factory"))
    from factory import check_python

    check_python()
    raise SystemExit(main())
