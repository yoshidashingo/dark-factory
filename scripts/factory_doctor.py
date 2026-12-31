#!/usr/bin/env python3
"""Read-only local prerequisite diagnostics for Factory."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = ROOT / "plugins" / "factory"
MAX_OUTPUT_BYTES = 65_536
MAX_VERSION_LENGTH = 128
_VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+(), -]{0,127}\Z")
_CONTEXT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_SERVER_VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}\Z")


CommandRunner = Callable[..., tuple[int, bytes] | None]


def _bounded_command(
    argv: list[str],
    *,
    env: dict[str, str],
    cwd: Path,
    timeout: float = 4.0,
) -> tuple[int, bytes] | None:
    """Run one read-only local probe with bounded output and a hard timeout."""

    try:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd),
            env=env,
            close_fds=True,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    assert process.stdout is not None and process.stderr is not None
    outputs = {"stdout": bytearray(), "stderr": bytearray()}
    overflow = threading.Event()
    kill_lock = threading.Lock()
    killed = False

    def kill() -> None:
        nonlocal killed
        with kill_lock:
            if killed:
                return
            killed = True
        try:
            process.kill()
        except (OSError, ProcessLookupError):
            pass

    def drain(name: str, stream: Any) -> None:
        try:
            while True:
                chunk = stream.read(4_096)
                if not chunk:
                    return
                available = MAX_OUTPUT_BYTES - len(outputs[name])
                if available > 0:
                    outputs[name].extend(chunk[:available])
                if len(chunk) > max(available, 0):
                    overflow.set()
                    kill()
                    return
        except (OSError, ValueError):
            overflow.set()
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    readers = [
        threading.Thread(target=drain, args=("stdout", process.stdout), daemon=True),
        threading.Thread(target=drain, args=("stderr", process.stderr), daemon=True),
    ]
    for reader in readers:
        reader.start()
    try:
        code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill()
        try:
            process.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            pass
        code = -1
    except OSError:
        kill()
        code = -1
    for reader in readers:
        reader.join(timeout=1)
    if overflow.is_set() or any(reader.is_alive() for reader in readers):
        return None
    return code, bytes(outputs["stdout"])


def _child_env(path: str, env: dict[str, str]) -> dict[str, str]:
    result = {"PATH": path}
    home = env.get("HOME")
    if home and Path(home).is_absolute():
        result["HOME"] = home
    userprofile = env.get("USERPROFILE")
    if userprofile and Path(userprofile).is_absolute():
        result["USERPROFILE"] = userprofile
    docker_config = env.get("DOCKER_CONFIG")
    if docker_config and Path(docker_config).is_absolute():
        result["DOCKER_CONFIG"] = docker_config
    return result


def _first_line(raw: bytes) -> str | None:
    try:
        value = raw.decode("utf-8", "strict").splitlines()[0].strip()
    except (UnicodeError, IndexError):
        return None
    if len(value) > MAX_VERSION_LENGTH or not _VERSION_RE.fullmatch(value):
        return None
    return value


def _simple_tool(
    name: str,
    version_args: list[str],
    version_pattern: re.Pattern[str],
    *,
    path: str,
    env: dict[str, str],
    cwd: Path,
    runner: CommandRunner,
) -> dict[str, Any]:
    executable = shutil.which(name, path=path)
    if executable is None:
        return {"status": "missing"}
    result = runner([executable, *version_args], env=_child_env(path, env), cwd=cwd, timeout=4.0)
    if result is None or result[0] != 0:
        return {"status": "unsupported"}
    line = _first_line(result[1])
    if line is None:
        return {"status": "unsupported"}
    match = version_pattern.fullmatch(line)
    if match is None:
        return {"status": "unsupported"}
    return {"status": "available", "version": match.group(1)}


def _local_endpoint(endpoint: Any) -> tuple[str, str] | None:
    if not isinstance(endpoint, str) or not endpoint or any(ord(char) < 32 for char in endpoint):
        return None
    try:
        parsed = urlsplit(endpoint)
    except ValueError:
        return None
    if (
        parsed.scheme == "unix"
        and not parsed.netloc
        and not parsed.query
        and not parsed.fragment
        and parsed.path.startswith("/")
    ):
        return "local_unix", parsed.path
    if (
        os.name == "nt"
        and parsed.scheme == "npipe"
        and not parsed.netloc
        and not parsed.query
        and not parsed.fragment
        and parsed.path
    ):
        if ".." not in parsed.path.split("/"):
            return "local_named_pipe", endpoint
    return None


def _docker_check(
    *,
    path: str,
    env: dict[str, str],
    cwd: Path,
    runner: CommandRunner,
) -> dict[str, Any]:
    executable = shutil.which("docker", path=path)
    if executable is None:
        return {"status": "missing", "client_status": "missing", "daemon_status": "not_checked"}
    child_env = _child_env(path, env)
    version_result = runner([executable, "--version"], env=child_env, cwd=cwd, timeout=4.0)
    if version_result is None or version_result[0] != 0:
        return {"status": "unsupported", "client_status": "unsupported", "daemon_status": "not_checked"}
    version_line = _first_line(version_result[1])
    version_match = re.fullmatch(r"Docker version ([A-Za-z0-9][A-Za-z0-9._+-]{0,63}),.*", version_line or "")
    if version_match is None:
        return {"status": "unsupported", "client_status": "unsupported", "daemon_status": "not_checked"}

    host_override = env.get("DOCKER_HOST")
    docker_context = env.get("DOCKER_CONTEXT")
    context_name: str | None = None
    command_prefix: list[str]
    if host_override:
        local = _local_endpoint(host_override)
        if local is None:
            return {
                "status": "unsupported",
                "client_status": "available",
                "client_version": version_match.group(1),
                "daemon_status": "remote_not_probed",
                "context_kind": "remote_not_probed",
            }
        context_kind, endpoint_path = local
        command_prefix = [executable, "--host", host_override]
        docker_child_env = dict(child_env)
    else:
        if docker_context:
            context_name = docker_context
        else:
            shown = runner(
                [executable, "context", "show"],
                env=child_env,
                cwd=cwd,
                timeout=4.0,
            )
            if shown is None or shown[0] != 0:
                return {
                    "status": "unsupported",
                    "client_status": "available",
                    "client_version": version_match.group(1),
                    "daemon_status": "context_unavailable",
                }
            context_name = _first_line(shown[1])
        if not isinstance(context_name, str) or not _CONTEXT_RE.fullmatch(context_name):
            return {
                "status": "unsupported",
                "client_status": "available",
                "client_version": version_match.group(1),
                "daemon_status": "context_unavailable",
            }
        inspected = runner(
            [executable, "context", "inspect", context_name],
            env=child_env,
            cwd=cwd,
            timeout=4.0,
        )
        if inspected is None or inspected[0] != 0:
            return {
                "status": "unsupported",
                "client_status": "available",
                "client_version": version_match.group(1),
                "daemon_status": "context_unavailable",
            }
        try:
            document = json.loads(inspected[1].decode("utf-8", "strict"))
            context = document[0] if isinstance(document, list) and len(document) == 1 else None
            endpoint = context["Endpoints"]["docker"]["Host"]
        except (UnicodeError, ValueError, KeyError, IndexError, TypeError):
            return {
                "status": "unsupported",
                "client_status": "available",
                "client_version": version_match.group(1),
                "daemon_status": "context_unavailable",
            }
        local = _local_endpoint(endpoint)
        if local is None:
            return {
                "status": "unsupported",
                "client_status": "available",
                "client_version": version_match.group(1),
                "daemon_status": "remote_not_probed",
                "context_kind": "remote_not_probed",
            }
        context_kind, endpoint_path = local
        command_prefix = [executable, "--context", context_name]
        docker_child_env = dict(child_env)

    if context_kind == "local_unix":
        try:
            socket_path = Path(endpoint_path).resolve(strict=True)
            if not stat.S_ISSOCK(socket_path.stat().st_mode):
                raise OSError
        except (OSError, RuntimeError):
            return {
                "status": "unreachable",
                "client_status": "available",
                "client_version": version_match.group(1),
                "daemon_status": "socket_unavailable",
                "context_kind": context_kind,
            }

    # Use only an explicit local endpoint/context. Never probe TCP, SSH or remote contexts.
    for key in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
        docker_child_env.pop(key, None)
    if host_override:
        command_prefix = [executable, "--host", host_override]
    info = runner(
        [*command_prefix, "info", "--format", "{{.ServerVersion}}"],
        env=docker_child_env,
        cwd=cwd,
        timeout=4.0,
    )
    if info is None or info[0] != 0:
        return {
            "status": "unreachable",
            "client_status": "available",
            "client_version": version_match.group(1),
            "daemon_status": "not_reachable",
            "context_kind": context_kind,
        }
    server_version = _first_line(info[1])
    if server_version is None or not _SERVER_VERSION_RE.fullmatch(server_version):
        return {
            "status": "unsupported",
            "client_status": "available",
            "client_version": version_match.group(1),
            "daemon_status": "invalid_response",
            "context_kind": context_kind,
        }
    return {
        "status": "available",
        "client_status": "available",
        "client_version": version_match.group(1),
        "daemon_status": "reachable",
        "server_version": server_version,
        "context_kind": context_kind,
    }


def _python_check(version: tuple[int, ...]) -> dict[str, str]:
    result = {"status": "available", "version": ".".join(map(str, version))}
    if version[:2] not in ((3, 12), (3, 14)):
        result["status"] = "unsupported" if version[:2] < (3, 12) else "unverified"
        result["detail"] = (
            "Factory supports Python 3.12 and 3.14 only; run it with python3.14 or python3.12."
        )
    return result


def diagnose(
    *,
    path: str | None = None,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    runner: CommandRunner = _bounded_command,
) -> dict[str, Any]:
    environment = dict(os.environ if env is None else env)
    search_path = path if path is not None else environment.get("PATH", os.defpath)
    current_dir = Path.cwd() if cwd is None else cwd

    checks: dict[str, Any] = {
        "python": _python_check(tuple(sys.version_info[:3])),
        "git": _simple_tool(
            "git", ["--version"],
            re.compile(r"git version ([A-Za-z0-9][A-Za-z0-9._+-]{0,63})(?: \([A-Za-z0-9][A-Za-z0-9._+, -]*\))?"),
            path=search_path, env=environment, cwd=current_dir, runner=runner,
        ),
        "gh": _simple_tool(
            "gh", ["--version"], re.compile(r"gh version ([A-Za-z0-9][A-Za-z0-9._+-]{0,63})(?:\s.*)?"),
            path=search_path, env=environment, cwd=current_dir, runner=runner,
        ),
    }

    codex = shutil.which("codex", path=search_path)
    if codex is None:
        checks["codex"] = {"status": "missing"}
    else:
        try:
            from factory.agents import _probe_codex_runtime

            with tempfile.TemporaryDirectory(prefix="factory-doctor-") as directory:
                codex_probe = _probe_codex_runtime(
                    str(Path(codex).resolve(strict=True)),
                    _child_env(search_path, environment),
                    Path(directory).resolve(),
                )
            checks["codex"] = {
                "status": "available",
                "version": codex_probe["version"],
                "runtime_capabilities": "verified",
            }
        except Exception:
            checks["codex"] = {"status": "unsupported", "runtime_capabilities": "unverified"}

    claude = shutil.which("claude", path=search_path)
    if claude is None:
        checks["claude_code"] = {"status": "missing"}
    else:
        try:
            from factory.agents import _probe_claude_runtime

            with tempfile.TemporaryDirectory(prefix="factory-doctor-") as directory:
                claude_probe = _probe_claude_runtime(
                    str(Path(claude).resolve(strict=True)),
                    _child_env(search_path, environment),
                    Path(directory).resolve(),
                )
            checks["claude_code"] = {
                "status": "available",
                "version": claude_probe["version"],
                "runtime_capabilities": "verified",
            }
        except Exception:
            checks["claude_code"] = {"status": "unsupported", "runtime_capabilities": "unverified"}

    checks["docker"] = _docker_check(
        path=search_path,
        env=environment,
        cwd=current_dir,
        runner=runner,
    )
    return {"candidate_check_id": "doctor", "checks": checks}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only diagnostics for local Factory prerequisites."
    )
    parser.add_argument("--json", action="store_true", help="emit the default JSON report")
    parser.parse_args(argv)
    sys.path.insert(0, str(PLUGIN_ROOT))
    report = diagnose()
    sys.stdout.write(json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    ready = {name: item["status"] == "available" for name, item in report["checks"].items()}
    # An unverified newer Python runs with a warning, so it does not block readiness.
    ready["python"] = report["checks"]["python"]["status"] != "unsupported"
    # Model stages need only the runtime that the operator chose.
    runtimes = {"codex": ready.pop("codex"), "claude-code": ready.pop("claude_code")}
    chosen = os.environ.get("FACTORY_AGENT_RUNTIME") or os.environ.get("DARK_FACTORY_AGENT_RUNTIME")
    runtime_ready = runtimes.get(chosen, False) if chosen else any(runtimes.values())
    return 0 if runtime_ready and all(ready.values()) else 1


if __name__ == "__main__":
    # The isolated launcher and scoped self-host refuse extra files in the plugin.
    sys.dont_write_bytecode = True
    raise SystemExit(main())
