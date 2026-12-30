#!/usr/bin/env python3
"""Run the reproducible local Factory verification contract."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable


ROOT = Path(__file__).resolve().parents[1]
SUPPORTED_PYTHON = ("3.12", "3.14")
_PYTHON_VERSION_RE = re.compile(r"Python (3\.\d+)\b")
_TEST_COUNT_RE = re.compile(r"Ran (\d+) tests? in ([0-9.]+)s")
_SKIPPED_COUNT_RE = re.compile(r"\bskipped=(\d+)")
_SKIP_RE = re.compile(r"skipped ['\"]([^'\"]+)['\"]")
_MAX_OUTPUT_BYTES = 12_000

_STATIC_CHECK = r"""
from pathlib import Path
import sys
root = Path(sys.argv[1])
excluded = {'.git', '__pycache__', '.lake', '.venv', 'venv', 'build', 'dist', 'node_modules'}
count = 0
for relative in ('plugins/factory', 'scripts', 'tests', 'formal'):
    base = root / relative
    if not base.is_dir():
        continue
    for path in sorted(base.rglob('*.py')):
        if any(part in excluded for part in path.relative_to(root).parts):
            continue
        source = path.read_text(encoding='utf-8')
        compile(source, str(path), 'exec', dont_inherit=True)
        count += 1
print(f'static_sources={count}')
"""


def _status(name: str, status: str, *, reason: str | None = None, **details: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"name": name, "status": status}
    if reason is not None:
        result["reason"] = reason
    result.update(details)
    return result


def _run(
    command: list[str],
    *,
    environment: dict[str, str],
    cwd: Path = ROOT,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> subprocess.CompletedProcess[str]:
    return runner(
        command,
        cwd=cwd,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def _version_probe(executable: str, expected: str, *, runner=_run) -> tuple[bool, str]:
    result = runner([executable, "--version"], environment=os.environ.copy())
    text = (result.stdout + result.stderr).strip()
    match = _PYTHON_VERSION_RE.search(text)
    return result.returncode == 0 and match is not None and match.group(1) == expected, text


def _summary_status(returncode: int, output: str) -> tuple[str, int | None, list[str]]:
    count_match = _TEST_COUNT_RE.search(output)
    test_count = int(count_match.group(1)) if count_match else None
    skip_reasons = list(dict.fromkeys(_SKIP_RE.findall(output)))[:50]
    if returncode == 0:
        return "PASS", test_count, skip_reasons
    return "FAIL", test_count, skip_reasons


def _check_command(
    name: str,
    command: list[str],
    *,
    environment: dict[str, str],
    runner=_run,
) -> dict[str, Any]:
    try:
        result = runner(command, environment=environment)
    except OSError as exc:
        return _status(name, "FAIL", reason=f"could not start {Path(command[0]).name}: {type(exc).__name__}")
    output = (result.stdout + result.stderr).strip()
    if name.endswith(":acceptance") or name.startswith("lean:") or name.startswith("docker:"):
        status, test_count, skip_reasons = _summary_status(result.returncode, output)
        details: dict[str, Any] = {"exit_code": result.returncode, "test_count": test_count}
        if skip_reasons:
            details["skipped_test_reasons"] = skip_reasons
        skipped_count = sum(int(n) for n in _SKIPPED_COUNT_RE.findall(output))
        if skipped_count:
            details["skipped_test_count"] = skipped_count
        if name.startswith(("lean:", "docker:")) and status == "PASS":
            if skipped_count or skip_reasons or not test_count:
                status = "FAIL"
                details["reason"] = "Required integration or proof tests were skipped or no tests ran"
            elif name.startswith("docker:") and test_count != 6:
                status = "FAIL"
                details["reason"] = "Docker contract must run all six integration tests"
        if status == "FAIL":
            details["diagnostic"] = output[-_MAX_OUTPUT_BYTES:]
        return _status(name, status, **details)
    details = {"exit_code": result.returncode}
    if result.returncode == 0:
        details["result"] = output[-1_000:]
        return _status(name, "PASS", **details)
    details["diagnostic"] = output[-_MAX_OUTPUT_BYTES:]
    return _status(name, "FAIL", **details)


def _python_environment(*, lean: str | None = None) -> dict[str, str]:
    environment = os.environ.copy()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONPATH"] = os.pathsep.join(
        (
            str(ROOT / "plugins" / "factory"),
            str(ROOT / "tests"),
        )
    )
    environment.pop("FACTORY_TEST_DOCKER", None)
    environment.pop("FACTORY_TEST_SOAK_SECONDS", None)
    if lean is None:
        environment.pop("FACTORY_LEAN", None)
    else:
        environment["FACTORY_LEAN"] = lean
    return environment


def _locate_lean(environment: dict[str, str]) -> tuple[str | None, str | None]:
    configured = environment.get("FACTORY_LEAN")
    if configured:
        lean = shutil.which(configured)
        if lean is None:
            return None, "FACTORY_LEAN was supplied but is not executable"
    else:
        lean = shutil.which("lean")
        if lean is None:
            return None, None
    lean = str(Path(lean).resolve())
    lake_path = Path(lean).parent / "lake"
    if not lake_path.is_file() or not os.access(lake_path, os.X_OK):
        return None, "matching lake executable is missing beside lean"
    try:
        lean_result = subprocess.run([lean, "--version"], capture_output=True, text=True, check=False)
        lake_result = subprocess.run([str(lake_path), "--version"], capture_output=True, text=True, check=False)
    except OSError:
        return None, "Lean or Lake could not be started"
    if lean_result.returncode != 0 or "Lean (version 4.31.0," not in lean_result.stdout:
        return None, "Lean must be version 4.31.0"
    if lake_result.returncode != 0 or "Lean version 4.31.0" not in lake_result.stdout:
        return None, "matching Lake must report Lean version 4.31.0"
    return lean, None


def run_contract(
    *,
    require_matrix: bool = False,
    require_lean: bool = False,
    docker: bool = False,
    which: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _run,
    environment: dict[str, str] | None = None,
) -> dict[str, Any]:
    base_environment = dict(os.environ if environment is None else environment)
    checks: list[dict[str, Any]] = []
    python_commands: dict[str, str] = {}
    for version in SUPPORTED_PYTHON:
        command = which(f"python{version}")
        if command is None:
            missing_status = "FAIL" if require_matrix else "SKIPPED"
            reason = f"python{version} was not found on PATH"
            checks.append(_status(f"python{version}:static", missing_status, reason=reason))
            checks.append(_status(f"python{version}:acceptance", missing_status, reason=reason))
            continue
        exact, detected = _version_probe(command, version, runner=runner)
        if not exact:
            reason = f"executable did not report Python {version}: {detected[:200]}"
            checks.append(_status(f"python{version}:static", "FAIL", reason=reason))
            checks.append(_status(f"python{version}:acceptance", "FAIL", reason=reason))
            continue
        python_commands[version] = command
        environment_for_python = _python_environment()
        static = _check_command(
            f"python{version}:static",
            [command, "-c", _STATIC_CHECK, str(ROOT)],
            environment=environment_for_python,
            runner=runner,
        )
        checks.append(static)
        acceptance = _check_command(
            f"python{version}:acceptance",
            [command, "-W", "error::ResourceWarning", "-m", "unittest", "discover", "-s", str(ROOT / "tests"), "-p", "test_*.py", "-v"],
            environment=environment_for_python,
            runner=runner,
        )
        checks.append(acceptance)

    lean, lean_error = _locate_lean(base_environment)
    if lean_error is not None:
        checks.append(
            _status(
                "lean:formal",
                "FAIL",
                reason=lean_error,
            )
        )
    elif lean is None:
        checks.append(
            _status(
                "lean:formal",
                "FAIL" if require_lean else "SKIPPED",
                reason="pinned Lean/Lake 4.31.0 not found; no installation or network fetch is attempted",
            )
        )
    elif "3.14" in python_commands:
        lean_tests = _check_command(
            "lean:formal",
            [
                python_commands["3.14"],
                "-W",
                "error::ResourceWarning",
                "-m",
                "unittest",
                "tests.test_lean.LeanOrderInvariantTests",
                "tests.test_lean.LeanFormalProjectTests",
                "tests.test_recipe_approval.RecipeApprovalLeanTests",
            ],
            environment=_python_environment(lean=lean),
            runner=runner,
        )
        checks.append(lean_tests)
    else:
        checks.append(
            _status(
                "lean:formal",
                "FAIL" if require_lean else "SKIPPED",
                reason="Python 3.14 is required to run the pinned Lean proof tests in this contract",
            )
        )

    if not docker:
        checks.append(
            _status(
                "docker:local-integration",
                "SKIPPED",
                reason="Docker is opt-in; default verification does not contact a container daemon",
            )
        )
    elif "3.14" not in python_commands:
        checks.append(
            _status(
                "docker:local-integration",
                "FAIL",
                reason="Docker mode requires Python 3.14 to be present in the local matrix",
            )
        )
    else:
        docker_environment = _python_environment(lean=lean)
        docker_environment["FACTORY_TEST_DOCKER"] = "1"
        docker_result = _check_command(
            "docker:local-integration",
            [
                python_commands["3.14"],
                "-W",
                "error::ResourceWarning",
                "-m",
                "unittest",
                "tests.test_preview.DockerPreviewIntegrationTests",
                "tests.test_preview.DockerPreviewOwnerLabelIntegrationTests",
                "tests.test_end_to_end.DockerFactoryEndToEndTests",
                "tests.test_business_rules.BusinessRuleTests.test_docker_e2e_accepts_correct_comparator_and_rejects_changed_comparator",
                "tests.test_business_workflow.BusinessWorkflowTests.test_docker_pipeline_verifies_live_binding_and_includes_it_in_report_and_receipt",
            ],
            environment=docker_environment,
            runner=runner,
        )
        checks.append(docker_result)

    summary = {
        "passed": sum(item["status"] == "PASS" for item in checks),
        "failed": sum(item["status"] == "FAIL" for item in checks),
        "skipped": sum(item["status"] == "SKIPPED" for item in checks),
    }
    return {
        "schema_version": 1,
        "contract": "dark-factory-local-verification-v1",
        "python_matrix": list(SUPPORTED_PYTHON),
        "docker_requested": docker,
        "checks": checks,
        "summary": summary,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-matrix", action="store_true", help="fail if the Python 3.12 or 3.14 interpreter is unavailable")
    parser.add_argument("--require-lean", action="store_true", help="fail if pinned Lean and matching Lake 4.31.0 are unavailable")
    parser.add_argument("--docker", action="store_true", help="opt in to local Docker integration tests")
    args = parser.parse_args(argv)
    report = run_contract(
        require_matrix=args.require_matrix,
        require_lean=args.require_lean,
        docker=args.docker,
    )
    sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return 1 if report["summary"]["failed"] else 0


if __name__ == "__main__":
    sys.dont_write_bytecode = True  # scoped self-host refuses __pycache__
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "factory"))
    from factory import check_python

    check_python()
    raise SystemExit(main())
