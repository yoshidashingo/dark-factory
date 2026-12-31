"""Exercise the two operator CLIs of an already verified Factory distribution."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def _environment(home: Path, tools: Path) -> dict[str, str]:
    if os.pathsep in str(tools):
        raise ValueError("Unsafe temporary search path")
    env = {
        "HOME": str(home), "XDG_CONFIG_HOME": str(home), "TMPDIR": str(home),
        "PATH": str(tools),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1",
        "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }
    if os.name == "nt":
        for key in ("SystemRoot", "SystemDrive", "PATHEXT"):
            if key in os.environ:
                env[key] = os.environ[key]
        for key in ("USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
            env[key] = str(home)
    return env


def _claude_stub(directory: Path) -> None:
    """Exercise the packaged runtime probe without a login or a real CLI."""
    directory.mkdir()
    options = (
        "--disable-slash-commands --effort --include-hook-events --json-schema --mcp-config "
        "--model --no-session-persistence --output-format --permission-mode --print "
        "--safe-mode --setting-sources --strict-mcp-config --system-prompt --tools"
    )
    if os.name == "nt":
        (directory / "claude.cmd").write_text(
            '@echo off\nif not "%~2"=="" exit /b 2\n'
            'if "%~1"=="--version" goto version\nif not "%~1"=="--help" exit /b 2\n'
            f'echo {options}\nexit /b 0\n:version\necho 2.1.351 (Claude Code)\n',
            encoding="ascii",
        )
    else:
        cli = directory / "claude"
        cli.write_text(
            '#!/bin/sh\n[ "$#" = 1 ] || exit 2\ncase "$1" in\n'
            "  --version) echo '2.1.351 (Claude Code)' ;;\n"
            f"  --help) echo '{options}' ;;\n"
            "  *) exit 2 ;;\nesac\n",
            encoding="ascii",
        )
        cli.chmod(0o700)


def _git_fixture(cwd: Path, env: dict[str, str]) -> tuple[Path, str]:
    # Only Git is needed after the doctor probes. Exclude the caller's
    # Git environment, template hooks and configuration.
    search = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
    git = shutil.which("git", path=search)
    if not git or not os.path.isabs(git):
        raise ValueError("Git is required for operator checks")
    if os.name == "nt":
        env["PATH"] = str(Path(git).parent)
        if any(shutil.which(tool, path=env["PATH"]) for tool in ("docker", "codex", "claude", "opencode")):
            raise ValueError("A dedicated Git directory is required")
    else:
        (Path(env["PATH"]) / "git").symlink_to(git)

    repo = cwd / "target"
    repo.mkdir()

    def run(*args: str) -> bytes:
        return subprocess.run(
            [git, "-c", f"core.hooksPath={os.devnull}", "-c", "maintenance.auto=false", *args],
            cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=15,
        ).stdout

    run("init", "--template=", "--initial-branch=main")
    for name in ("first", "second"):
        (repo / name).write_bytes(b"same")
    run("add", "first", "second")
    run("commit", "-m", "snapshot")
    (repo / "second").write_bytes(b"uncommitted")
    return repo, run("rev-parse", "HEAD").decode("ascii").strip()


def _probe(script: Path, args: list[str], cwd: Path, env: dict[str, str],
           code: int, expected: dict[str, object]) -> None:
    if script.is_symlink() or not script.is_file():
        raise ValueError("Missing operator script")
    result = subprocess.run(
        [sys.executable, "-I", "-S", str(script), *args],
        cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
    )
    # An unsupported Python warns first; any other diagnostic still fails.
    stderr = b"".join(line for line in result.stderr.splitlines(keepends=True)
                      if not line.startswith(b"factory: warning: Python "))
    # Require the exact wire format, including no duplicate keys, extra fields,
    # stderr diagnostics or echoed recipe values. Never forward child output.
    output = json.dumps(expected, sort_keys=True, separators=(",", ":")) + os.linesep
    if result.returncode != code or stderr or result.stdout != output.encode("ascii"):
        raise ValueError("Unexpected operator response")


def _expected_python() -> dict[str, str]:
    """What the packaged doctor reports for this interpreter."""
    version = sys.version_info[:3]
    result = {"status": "available", "version": ".".join(map(str, version))}
    if version[:2] not in ((3, 12), (3, 14)):
        result["status"] = "unsupported" if version[:2] < (3, 12) else "unverified"
        result["detail"] = "Factory supports Python 3.12 and 3.14 only; run it with python3.14 or python3.12."
    return result


def check_operators(root: Path, *, installed: bool) -> dict[str, object]:
    """Run from a separate cwd with no application, daemon or model credentials."""
    stage = "doctor"
    try:
        root = root.resolve(strict=True)
        scripts = root / "scripts"
        if scripts.is_symlink():
            raise ValueError("Unexpected scripts link")
        with tempfile.TemporaryDirectory(prefix="factory-operators-") as tmp:
            cwd = Path(tmp).resolve()
            home, tools = cwd / "home", cwd / "bin"
            home.mkdir()
            tools.mkdir()
            env = _environment(home, tools)
            doctor = scripts / "factory_doctor.py"
            missing = {
                "python": _expected_python(),
                **{tool: {"status": "missing"} for tool in ("git", "gh", "codex", "claude_code")},
                "docker": {"status": "missing", "client_status": "missing", "daemon_status": "not_checked"},
            }
            _probe(doctor, ["--json"], cwd, env, 1, {
                "candidate_check_id": "doctor", "checks": missing,
            })

            # Git, gh and Docker are still absent, so the overall exit is 1.
            # An import failure in factory.agents would report "unsupported".
            stage = "doctor runtime probe"
            stub = cwd / "stub"
            _claude_stub(stub)
            _probe(doctor, ["--json"], cwd, _environment(home, stub), 1, {
                "candidate_check_id": "doctor",
                "checks": {
                    **missing,
                    "claude_code": {
                        "status": "available", "version": "2.1.351", "runtime_capabilities": "verified",
                    },
                },
            })

            stage = "Git fixture"
            repo, revision = _git_fixture(cwd, env)
            stage = "recipe snapshot"
            recipe = cwd / "recipe.json"
            cli = scripts / "factory_recipe_check.py"
            args = ["--repo", str(repo), "--recipe", str(recipe)]
            checks = [
                {"id": category, "category": category, "description": "Fixture", "argv": ["python3", "-V"]}
                for category in ("static", "acceptance", "red_team")
            ]
            document = {
                "version": 1, "image": "python:3.11-slim", "argv": ["python3", "-m", "http.server"],
                "port": 8000, "health_path": "/", "checks": checks,
            }
            common = {
                "candidate_check_id": "recipe-check", "check_ids": [item["id"] for item in checks],
                "missing_categories": [], "duplicate_check_ids": [],
            }
            recipe.write_text(json.dumps(document), encoding="utf-8")
            _probe(cli, args, cwd, env, 0, {
                **common, "accepted": True, "errors": [], "revision": revision,
                "snapshot_capacity": {
                    "total_files": 2, "total_bytes": 8, "limit_files": 2000, "limit_bytes": 16_777_216,
                },
            })
            stage = "recipe redaction"
            checks[0]["PRIVATE_MARKER"] = "DO_NOT_ECHO"
            recipe.write_text(json.dumps(document), encoding="utf-8")
            _probe(cli, args, cwd, env, 1, {
                **common, "accepted": False, "errors": ["invalid_recipe"],
                "recipe_error": "checks[0] has missing or unexpected keys.",
            })
            # Do not mask a missing CLI bytecode guard by passing Python -B.
            stage = "plugin bytecode"
            plugin = root if installed else root / "plugins" / "factory"
            if any(plugin.rglob("__pycache__")):
                raise ValueError("Unexpected bytecode directory")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        raise ValueError(f"Packaged operator check failed ({stage})") from None
    return {
        "location": "installed" if installed else "archive",
        "doctor_missing_tools": True, "doctor_claude_stub": True,
        "recipe_snapshot": True, "recipe_redaction": True,
    }


if __name__ == "__main__":
    sys.dont_write_bytecode = True  # scoped self-host refuses __pycache__
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "factory"))
    from factory import check_python

    check_python()
    raise SystemExit("operator_smoke.py is run by factory_package_smoke.py")
