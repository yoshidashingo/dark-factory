#!/usr/bin/env python3
"""Run the reproducible local Factory verification contract."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable


ROOT = Path(__file__).resolve().parents[1]
SUPPORTED_PYTHON = ("3.12", "3.14")
_PYTHON_VERSION_RE = re.compile(r"Python (3\.\d+)\b")
_TEST_COUNT_RE = re.compile(r"Ran (\d+) tests? in ([0-9.]+)s")
_SKIPPED_COUNT_RE = re.compile(r"\bskipped=(\d+)")
_SKIP_RE = re.compile(r"skipped ['\"]([^'\"]+)['\"]")
_MAX_OUTPUT_BYTES = 12_000
# Per module in --jobs mode; the slowest one took about 4 minutes when measured.
_MODULE_TIMEOUT_SECONDS = 1800
# unittest leaves the tests of a class or module skipped in its setUp out of "Ran N".
_FIXTURE_SKIP_RE = re.compile(r"^setUp(?:Class|Module) \(([\w.]+)\) \.\.\. skipped ", re.MULTILINE)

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

_DISCOVERY_COUNT = r"""
import collections, json, sys, unittest
sys.path.insert(0, sys.argv[1])
def visit(suite, counts):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            visit(test, counts)
        else:
            counts[f'{type(test).__module__}.{type(test).__qualname__}'] += 1
            counts[type(test).__module__] += 1
def discover(pattern):
    return unittest.defaultTestLoader.discover(sys.argv[1], pattern)
total = discover('test_*.py').countTestCases()
files = {}
for name in sys.argv[2:]:
    suite = discover(name)
    owners = collections.Counter()
    visit(suite, owners)
    files[name] = {'total': suite.countTestCases(), 'owners': owners}
# stderr is appended after stdout, so writing here keeps our line the last one.
print('\ndiscovery=' + json.dumps({'total': total, 'files': files}), file=sys.stderr)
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


def _kill_tree(root: int) -> None:
    """Kill a child's process group and every descendant, including new sessions."""
    groups = {root}
    pids = {root}
    while True:
        # Stop before looking again, so that nothing can fork past the listing.
        for group in groups:
            try:
                os.killpg(group, signal.SIGSTOP)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            listing = subprocess.run(
                ["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "pgid="],
                capture_output=True, text=True, check=False,
            ).stdout
        except OSError:
            break  # Without ps, only the groups already known can be killed.
        found = False
        for line in listing.splitlines():
            pid, parent, group = map(int, line.split())
            if pid not in pids and (parent in pids or group in groups):
                pids.add(pid)
                groups.add(group)
                found = True
        if not found:
            break
    for group in groups:
        try:
            os.killpg(group, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def _run_pool(
    commands: list[list[str]], *, environment: dict[str, str], jobs: int, timeout: float
) -> list[tuple[int | None, str]]:
    """Run commands at most `jobs` at once; a return code of None means timeout."""
    results: list[tuple[int | None, str]] = [(None, "")] * len(commands)
    pending = list(enumerate(commands))
    running: dict[int, tuple[subprocess.Popen, Any, Any, float]] = {}
    received: list[int] = []
    previous = {}
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        # The children have their own sessions, so a terminal signal only reaches us.
        if signal.getsignal(number) != signal.SIG_IGN:
            previous[number] = signal.signal(number, lambda got, _frame: received.append(got))
    try:
        while (pending or running) and not received:
            while pending and len(running) < jobs and not received:
                index, command = pending.pop(0)
                # Files, not pipes: a leftover grandchild cannot hold the run open.
                stdout, stderr = tempfile.TemporaryFile(), tempfile.TemporaryFile()
                process = subprocess.Popen(
                    command, cwd=ROOT, env=environment, stdin=subprocess.DEVNULL,
                    stdout=stdout, stderr=stderr, start_new_session=True,
                )
                running[index] = (process, stdout, stderr, time.monotonic() + timeout)
            for index, (process, stdout, stderr, deadline) in list(running.items()):
                returncode = process.poll()
                if returncode is None and time.monotonic() < deadline:
                    continue
                _kill_tree(process.pid)
                process.wait()
                output = ""
                for stream in (stdout, stderr):
                    stream.seek(0)
                    output += stream.read().decode("utf-8", errors="replace")
                    stream.close()
                results[index] = (returncode, output)
                del running[index]
            time.sleep(0.05)
    finally:
        try:
            for process, stdout, stderr, _deadline in running.values():
                _kill_tree(process.pid)
                process.wait()
                stdout.close()
                stderr.close()
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
    if received:
        if received[0] == signal.SIGINT:
            raise KeyboardInterrupt
        raise SystemExit(128 + received[0])
    return results


def _parallel_acceptance(
    name: str,
    python: str,
    *,
    tests: Path,
    environment: dict[str, str],
    jobs: int,
    timeout: float = _MODULE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Run each test file in its own `discover` process and merge the results."""
    # The largest files go first, as a cheap stand-in for the longest.
    sizes = {path.name: path.stat().st_size for path in tests.rglob("test_*.py")}
    modules = sorted(sizes, key=lambda module: (-sizes[module], module))
    prefix = [python, "-W", "error::ResourceWarning"]
    commands = [prefix + ["-c", _DISCOVERY_COUNT, str(tests), *modules]]
    commands += [prefix + ["-m", "unittest", "discover", "-s", str(tests), "-p", module, "-v"] for module in modules]
    try:
        results = _run_pool(commands, environment=environment, jobs=jobs, timeout=timeout)
    except OSError as exc:
        return _status(name, "FAIL", reason=f"could not run the test processes: {type(exc).__name__}")

    discovery_code, discovery_output = results[0]
    # The last line is ours; importing the tests may print the same text before it.
    markers = re.findall(r"^discovery=(.*)$", discovery_output, re.MULTILINE)
    discovery = json.loads(markers[-1]) if discovery_code == 0 and markers else None

    test_count = not_run = skipped_count = exit_code = 0
    skip_reasons: list[str] = []
    mismatches: list[str] = []
    failures: list[tuple[str, str]] = []
    for module, (returncode, output) in sorted(zip(modules, results[1:])):
        counts = _TEST_COUNT_RE.findall(output)
        ran = int(counts[-1][0]) if counts else None
        test_count += ran or 0
        skip_reasons += _SKIP_RE.findall(output)
        skipped_count += sum(int(n) for n in _SKIPPED_COUNT_RE.findall(output))
        if discovery:
            found = discovery["files"][module]
            unrun = sum(found["owners"].get(owner, 0) for owner in set(_FIXTURE_SKIP_RE.findall(output)))
            not_run += unrun
            if (ran or 0) + unrun != found["total"]:
                mismatches.append(
                    f"{module}: ran {ran or 0} tests and skipped {unrun} by fixture, but discovery found {found['total']}"
                )
        # Python 3.12+ exits 5 for a file that holds no tests; discover as a whole does not.
        if ran is None or (returncode != 0 and not (returncode == 5 and ran == 0)):
            outcome = "timed out" if returncode is None else f"exit {returncode}"
            failures.append((f"{module}: {outcome}", output))
            exit_code = exit_code or returncode or 1

    reason = None
    if failures:
        reason = "failed modules: " + ", ".join(title for title, _output in failures)
    elif discovery is None:
        reason = "could not count the discovered tests"
        failures.append(("discovery", discovery_output))
    elif mismatches:
        reason = "; ".join(mismatches)
    elif test_count + not_run != discovery["total"]:
        reason = f"ran {test_count} tests and skipped {not_run} by fixture, but discovery found {discovery['total']}"
    elif not test_count:
        reason = "no tests ran"

    details: dict[str, Any] = {"exit_code": exit_code or (1 if reason else 0), "test_count": test_count}
    if skip_reasons:
        details["skipped_test_reasons"] = list(dict.fromkeys(skip_reasons))[:50]
    if skipped_count:
        details["skipped_test_count"] = skipped_count
    if reason is None:
        return _status(name, "PASS", **details)
    share = _MAX_OUTPUT_BYTES // max(len(failures), 1)
    details["diagnostic"] = "\n".join(f"== {title}\n{output.strip()[-share:]}" for title, output in failures)
    return _status(name, "FAIL", reason=reason, **details)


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
    jobs: int = 1,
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
        if jobs > 1:
            acceptance = _parallel_acceptance(
                f"python{version}:acceptance",
                command,
                tests=ROOT / "tests",
                environment=environment_for_python,
                jobs=jobs,
            )
        else:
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
    parser.add_argument("--jobs", type=int, default=1, help="run up to N test modules at once in each acceptance check (default: 1)")
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be 1 or more")
    report = run_contract(
        require_matrix=args.require_matrix,
        require_lean=args.require_lean,
        docker=args.docker,
        jobs=args.jobs,
    )
    sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return 1 if report["summary"]["failed"] else 0


if __name__ == "__main__":
    sys.dont_write_bytecode = True  # scoped self-host refuses __pycache__
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "factory"))
    from factory import check_python

    check_python()
    raise SystemExit(main())
