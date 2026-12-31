#!/usr/bin/env python3
"""Check whether fixed acceptance checks notice one deliberate requirement violation.

``pin`` fixes the comparison before anything runs. ``run`` starts the base
version and the mutated version in the existing isolated preview and reports
detected, missed or inconclusive. It reads the repository through Git objects
only, writes no Factory state, and has no effect on any Factory gate.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any

if __name__ == "__main__":
    sys.dont_write_bytecode = True  # before the imports below
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "factory"))
from factory import branch, preview, self_host  # noqa: E402
from factory.agents import STOP_REQUESTED  # noqa: E402
from factory.sources import Repository, SourceError  # noqa: E402
from factory_eval import (  # noqa: E402
    _CASE_ID_RE,
    _FULL_COMMIT_RE,
    EvaluationError,
    _decode_json,
    _read_json_bytes,
    _safe_repo_path,
    _text,
)
from factory_review_eval import _count, _object  # noqa: E402

# A check exits with this code only when its own assertion failed. Python uses
# 1 for any crash and Docker uses 125-127, so those never count as detection.
ASSERTION_EXIT_CODE = 10
MAX_COMPARISONS = 20
MAX_SECONDS = 3_600
DEFAULT_SECONDS = 900
OUTCOMES = ("detected", "missed", "inconclusive")
_SPEC_FIELDS = {"schema_version", "comparison_id", "base_commit", "target", "mutation", "build", "witness"}
_PLAN_FIELDS = {"schema_version", "kind", "spec", "recipe_sha256", "image_id",
                "base_snapshot_sha256", "mutant_snapshot_sha256"}
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


class _Inconclusive(Exception):
    """The comparison does not hold; carries only fixed identifiers."""

    def __init__(self, reason: str, *, leftover: str | None = None, exit_code: int = 1):
        super().__init__(reason)
        self.reason, self.leftover, self.exit_code = reason, leftover, exit_code


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _CASE_ID_RE.fullmatch(value):
        raise EvaluationError(f"{label} must be a lowercase identifier")
    return value


def validate_spec(document: Any) -> dict[str, Any]:
    spec = _object(document, _SPEC_FIELDS, "Comparison")
    if spec["schema_version"] != 1:
        raise EvaluationError("Unsupported comparison")
    _identifier(spec["comparison_id"], "comparison_id")
    if (not isinstance(spec["base_commit"], str) or not _FULL_COMMIT_RE.fullmatch(spec["base_commit"])
            or spec["base_commit"] != spec["base_commit"].lower()):
        raise EvaluationError("base_commit must be a full lowercase commit ID")
    target = _object(spec["target"], {"requirement", "condition", "check_ids"}, "Target")
    _identifier(target["requirement"], "requirement")
    _identifier(target["condition"], "condition")
    ids = target["check_ids"]
    if (not isinstance(ids, list) or len(ids) > preview.MAX_CHECKS
            or not all(isinstance(item, str) for item in ids) or len(set(ids)) != len(ids)):
        raise EvaluationError("Target check_ids must be a list of unique check IDs")
    mutation = _object(spec["mutation"], {"path", "before", "after"}, "Mutation")
    _safe_repo_path(mutation["path"])
    for name in ("before", "after"):
        try:
            _text(mutation[name], f"mutation {name}", maximum=2_000).encode()
        except UnicodeEncodeError as exc:
            raise EvaluationError(f"Invalid mutation {name}") from exc
    if mutation["before"] == mutation["after"]:
        raise EvaluationError("The mutation must change the file")
    _object(spec["witness"], {"argv", "timeout_seconds"}, "Witness")
    return spec


def _with_checks(recipe: dict[str, Any], checks: list[dict[str, Any]]) -> dict[str, Any]:
    try:
        return preview.normalize_recipe({**recipe, "checks": checks})
    except preview.PreviewError as exc:
        raise EvaluationError("The build or witness command is invalid") from exc


def _steps(spec: dict[str, Any], recipe: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Each step gets its own container, so nothing carries over between them."""
    acceptance = {item["id"] for item in recipe["checks"] if item["category"] == "acceptance"}
    if not acceptance:
        raise EvaluationError("The recipe has no acceptance check")
    if not set(spec["target"]["check_ids"]) <= acceptance:
        raise EvaluationError("Target check_ids must name acceptance checks in the recipe")
    # The application may be unable to start, so the build runs beside an idle server.
    idle = {**recipe, "health_path": "/", "argv": [
        "python3", "-I", "-m", "http.server", str(recipe["port"]), "--bind", "127.0.0.1", "--directory", "/tmp"]}
    return [
        ("build", _with_checks(idle, [{
            "id": "build", "category": "static", "description": "Build the version.", "argv": spec["build"]}])),
        ("witness", _with_checks(recipe, [{
            "id": "witness", "category": "acceptance", "description": "Show the mutation.", **spec["witness"]}])),
        ("checks", recipe),
    ]


def _load_recipe(path: Path, repo: Repository) -> dict[str, Any]:
    try:
        return preview.load_recipe(path, repo.root)
    except (ValueError, RecursionError) as exc:  # PreviewError, or a number or nesting beyond the JSON limits.
        raise EvaluationError("The recipe is not usable; see factory_recipe_check.py") from exc


def _image_id(image: str) -> str:
    """Resolve the recipe image to its immutable local ID."""
    _context, endpoint, environment = preview._check_local_docker(preview._docker_environment())
    result = preview._bounded_process(
        ["docker", "--host", endpoint, "image", "inspect", image, "--format", preview._IMAGE_INSPECT_FORMAT],
        timeout=preview._DOCKER_TIMEOUT, environment=environment,
    )
    identifier = result["stdout"].strip()
    if result["timed_out"] or result["returncode"] != 0 or not preview._IMAGE_ID_RE.fullmatch(identifier):
        raise preview.PreviewError("recipe image is not available locally")
    return identifier


def _snapshot_sha256(root: Path) -> str:
    rows = [
        [path.relative_to(root).as_posix(), path.stat().st_mode & 0o777, hashlib.sha256(path.read_bytes()).hexdigest()]
        for path in sorted(root.rglob("*")) if path.is_file()
    ]
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def _check_stop() -> None:
    """Leave before more work once the run was interrupted or its time limit has passed."""
    preview.exit_if_terminated()
    stop = STOP_REQUESTED.get()
    if stop is not None and stop.is_set():
        raise _Inconclusive("time_limit")


def _export_versions(repo: Repository, spec: dict[str, Any], directory: Path) -> tuple[Path, Path, int]:
    """Write both versions from the pinned commit and return the mutated line number."""
    versions = []
    for _ in range(2):
        _check_stop()
        # A container can read its mount source, so the name must not say which version it is.
        try:
            versions.append(branch.export_revision_snapshot(repo, spec["base_commit"], directory / uuid.uuid4().hex))
        except (branch.BranchError, SourceError, OSError) as exc:
            raise EvaluationError("The base version could not be exported") from exc
    base, mutant = versions
    mutation = spec["mutation"]
    path = mutant.joinpath(*mutation["path"].split("/"))
    before = mutation["before"].encode()
    content = path.read_bytes() if path.is_file() else b""
    position = content.find(before)
    if position < 0 or content.find(before, position + 1) >= 0:
        raise EvaluationError("The mutation must match exactly one place in the base version")
    path.write_bytes(content[:position] + mutation["after"].encode() + content[position + len(before):])
    return base, mutant, content.count(b"\n", 0, position) + 1


def pin(repo: Repository, spec: dict[str, Any], recipe_path: Path) -> dict[str, Any]:
    recipe = _load_recipe(recipe_path, repo)
    _steps(spec, recipe)
    with tempfile.TemporaryDirectory(prefix="dark-factory-") as temporary:
        base, mutant, _line = _export_versions(repo, spec, Path(temporary))
        digests = _snapshot_sha256(base), _snapshot_sha256(mutant)
    try:
        image_id = _image_id(recipe["image"])
    except preview.PreviewError as exc:
        raise EvaluationError("Local Docker or the recipe image is unavailable") from exc
    return {
        "schema_version": 1, "kind": "mutation_comparison_plan", "spec": spec,
        "recipe_sha256": self_host.recipe_digest(recipe), "image_id": image_id,
        "base_snapshot_sha256": digests[0], "mutant_snapshot_sha256": digests[1],
    }


def validate_plan(document: Any) -> dict[str, Any]:
    plan = _object(document, _PLAN_FIELDS, "Comparison plan")
    if plan["schema_version"] != 1 or plan["kind"] != "mutation_comparison_plan":
        raise EvaluationError("Unsupported comparison plan")
    validate_spec(plan["spec"])
    for name in ("recipe_sha256", "base_snapshot_sha256", "mutant_snapshot_sha256"):
        if not isinstance(plan[name], str) or not _SHA256_RE.fullmatch(plan[name]):
            raise EvaluationError(f"Invalid {name}")
    if not isinstance(plan["image_id"], str) or not preview._IMAGE_ID_RE.fullmatch(plan["image_id"]):
        raise EvaluationError("Invalid image_id")
    return plan


def _run_step(snapshot: Path, step: str, recipe: dict[str, Any], trial: str) -> list[dict[str, Any]]:
    """Run one step in a new container and keep only identifiers and exit codes."""
    preview.exit_if_terminated()
    deployment = None
    try:
        deployment = preview.deployment(snapshot, recipe, run_id=trial)
        with deployment as environment:
            results = environment.run_checks()
    except (Exception, KeyboardInterrupt, SystemExit) as exc:
        cleanup = "not_started" if deployment is None else deployment.cleanup_status.get("status")
        leftover = None if cleanup in {"removed", "not_started"} else deployment.container_name
        exit_code = 1
        if isinstance(exc, KeyboardInterrupt):
            reason, exit_code = "interrupted", 130
        elif isinstance(exc, SystemExit):
            reason, exit_code = "interrupted", exc.code
        elif isinstance(exc, preview.PreviewStoppedError):
            reason = "time_limit"
        elif not isinstance(exc, preview.PreviewError):
            raise
        elif leftover is not None:
            reason = "cleanup_unconfirmed"
        elif cleanup == "not_started" or step == "build":
            reason = "environment_unavailable"
        elif deployment.health["status"] != "healthy":
            reason = "start_failed"
        else:
            reason = "preview_failed"
        raise _Inconclusive(reason, leftover=leftover, exit_code=exit_code) from exc
    return [{"id": item["id"], "status": _check_status(item), "exit_code": item.get("exit_code")} for item in results]


def _check_status(result: dict[str, Any]) -> str:
    if result.get("timed_out") is not False:
        return "timed_out" if result.get("timed_out") else "error"
    if result["passed"] is True:
        return "passed"
    return "assertion_failed" if result.get("exit_code") == ASSERTION_EXIT_CODE else "error"


def _failed(rows: list[dict[str, Any]]) -> list[str]:
    """Return failed assertions. Any other failure means that the comparison does not hold."""
    for status, reason in (("timed_out", "check_timed_out"), ("error", "check_error")):
        if any(row["status"] == status for row in rows):
            raise _Inconclusive(reason)
    return [row["id"] for row in rows if row["status"] == "assertion_failed"]


def compare(repo: Repository, plan: dict[str, Any], plan_sha256: str, recipe_path: Path) -> tuple[dict[str, Any], int]:
    """Run one pinned comparison. The second value is a process exit code."""
    spec = plan["spec"]
    target = spec["target"]
    result: dict[str, Any] = {
        "comparison_id": spec["comparison_id"], "plan_sha256": plan_sha256, "outcome": "inconclusive", "reason": None,
        "stopped_at": None, "target": target, "base_commit": spec["base_commit"], "image_id": plan["image_id"],
        "mutation": {"path": spec["mutation"]["path"], "line": None},
        "conditions": dict.fromkeys(("recipe", "versions", "image"), "not_checked"),
        "checks": {"base": [], "mutant": []}, "failed_checks": [], "leftover_container": None,
    }
    trial = uuid.uuid4().hex
    place = {"version": None, "step": "conditions"}

    def matched(name: str, same: bool) -> None:
        result["conditions"][name] = "matched" if same else "changed"
        if not same:
            raise _Inconclusive(f"{name}_changed")

    try:
        _check_stop()
        try:
            recipe = _load_recipe(recipe_path, repo)
        except EvaluationError as exc:
            raise _Inconclusive("recipe_unavailable") from exc
        matched("recipe", self_host.recipe_digest(recipe) == plan["recipe_sha256"])
        # Use the pinned ID from here on: a tag that moves later cannot change the comparison.
        try:
            steps = _steps(spec, {**recipe, "image": plan["image_id"]})
        except EvaluationError as exc:
            raise _Inconclusive("plan_unusable") from exc
        with tempfile.TemporaryDirectory(prefix="dark-factory-") as temporary:
            try:
                base, mutant, result["mutation"]["line"] = _export_versions(repo, spec, Path(temporary))
            except EvaluationError as exc:
                raise _Inconclusive("base_unavailable") from exc
            _check_stop()
            matched("versions", (_snapshot_sha256(base), _snapshot_sha256(mutant))
                    == (plan["base_snapshot_sha256"], plan["mutant_snapshot_sha256"]))
            try:
                image_id = _image_id(recipe["image"])
            except preview.PreviewStoppedError as exc:
                raise _Inconclusive("time_limit") from exc
            except preview.PreviewError as exc:
                raise _Inconclusive("environment_unavailable") from exc
            matched("image", image_id == plan["image_id"])
            for version, snapshot in (("base", base), ("mutant", mutant)):
                for step, step_recipe in steps:
                    place = {"version": version, "step": step}
                    rows = _run_step(snapshot, step, step_recipe, trial)
                    if step == "build":
                        if rows[0]["status"] == "timed_out":
                            raise _Inconclusive("check_timed_out")
                        if rows[0]["status"] != "passed":
                            raise _Inconclusive("build_failed")
                    elif step == "witness":
                        # Without this, a change that alters nothing would count as missed.
                        if bool(_failed(rows)) != (version == "mutant"):
                            raise _Inconclusive("mutation_not_shown")
                    else:
                        result["checks"][version] = rows
                        result["failed_checks"] = _failed(rows)
                        if version == "base" and result["failed_checks"]:
                            raise _Inconclusive("base_check_failed")
        if set(target["check_ids"]) & set(result["failed_checks"]):
            result.update(outcome="detected", reason="target_assertion_failed")
        elif result["failed_checks"]:
            result.update(outcome="missed", reason="only_other_assertions_failed")
        else:
            result.update(outcome="missed", reason=(
                "target_checks_passed" if target["check_ids"] else "no_check_for_condition"))
        return result, 0
    except _Inconclusive as exc:
        result.update(reason=exc.reason, stopped_at=place, leftover_container=exc.leftover)
        return result, exc.exit_code
    except (KeyboardInterrupt, SystemExit) as exc:
        result.update(reason="interrupted", stopped_at=place)
        return result, exc.code if isinstance(exc, SystemExit) else 130


def run(repo: Repository, comparisons: list[tuple[dict[str, Any], str, Path]], *,
        max_seconds: int = DEFAULT_SECONDS) -> tuple[dict[str, Any], int]:
    """Run every comparison within one time limit and count the outcomes."""
    if not 1 <= len(comparisons) <= MAX_COMPARISONS:
        raise EvaluationError(f"Give 1 to {MAX_COMPARISONS} comparisons")
    if len({plan["spec"]["comparison_id"] for plan, _digest, _path in comparisons}) != len(comparisons):
        raise EvaluationError("Duplicate comparison_id")
    expired = threading.Event()
    timer = threading.Timer(max_seconds, expired.set)
    timer.daemon = True
    # Hold a termination signal back over all containers, not only within each one.
    termination = preview._DeferredTermination()
    stop_token, termination_token = STOP_REQUESTED.set(expired), preview._TERMINATION.set(termination)
    results, code = [], 0
    termination.install()
    timer.start()
    try:
        for plan, digest, recipe_path in comparisons:
            result, status = compare(repo, plan, digest, recipe_path)
            results.append(result)
            code = max(code, status)
            if result["reason"] == "interrupted":
                break
    finally:
        timer.cancel()
        termination.restore()
        preview._TERMINATION.reset(termination_token)
        STOP_REQUESTED.reset(stop_token)
    if termination.number is not None:
        # The signal may arrive during the last cleanup, after every result is known.
        code = 128 + termination.number
    return {
        "schema_version": 1, "kind": "mutation_comparison_result", "affects_gates": False,
        "assertion_exit_code": ASSERTION_EXIT_CODE,
        "totals": {name: sum(item["outcome"] == name for item in results) for name in OUTCOMES},
        "not_run": [plan["spec"]["comparison_id"] for plan, _digest, _path in comparisons[len(results):]],
        "comparisons": results,
    }, code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    command = actions.add_parser("pin", help="fix one comparison and print its plan")
    command.add_argument("--repo", type=Path, required=True)
    command.add_argument("--comparison", type=Path, required=True)
    command.add_argument("--recipe", type=Path, required=True, help="operator recipe JSON outside the repository")
    command = actions.add_parser("run", help="run pinned comparisons in the isolated preview")
    command.add_argument("--repo", type=Path, required=True)
    command.add_argument("--plan", type=Path, nargs=2, action="append", required=True, metavar=("PLAN", "RECIPE"))
    command.add_argument("--max-seconds", type=int, default=DEFAULT_SECONDS)
    args = parser.parse_args(argv)
    code = 0
    try:
        try:
            repo = Repository(args.repo)
        except SourceError as exc:
            raise EvaluationError("The repository is not usable") from exc
        if args.action == "pin":
            report = pin(repo, validate_spec(_decode_json(_read_json_bytes(args.comparison))), args.recipe)
        else:
            _count(args.max_seconds, "time limit", minimum=1, maximum=MAX_SECONDS)
            comparisons = []
            for plan_path, recipe_path in args.plan:
                raw = _read_json_bytes(plan_path)
                comparisons.append((validate_plan(_decode_json(raw)), hashlib.sha256(raw).hexdigest(), recipe_path))
            report, code = run(repo, comparisons, max_seconds=args.max_seconds)
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    except (EvaluationError, OSError) as exc:
        message = str(exc) if isinstance(exc, EvaluationError) else "A local file operation failed"
        print(f"factory_mutation_check: {message}", file=sys.stderr)
        return 2
    return code


if __name__ == "__main__":
    sys.dont_write_bytecode = True  # scoped self-host refuses __pycache__
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "factory"))
    from factory import check_python

    check_python()
    raise SystemExit(main())
