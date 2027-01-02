#!/usr/bin/env python3
"""Validate a versioned Factory ZIP before extracting or installing it."""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import platform
import re
import secrets
import selectors
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import zipfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Literal

try:  # Support both `python scripts/factory_package_smoke.py` and test imports.
    from .operator_smoke import check_operators
    from .package_factory import (
        CLAUDE_MARKETPLACE,
        CLAUDE_PLUGIN,
        CODEX_MARKETPLACE,
        CODEX_PLUGIN,
        FORMAL_TEST_SUPPORT_PATHS,
        OPENCODE_SKILLS,
        OPENCODE_VERSION,
        OPERATOR_PATHS,
        SKILLS,
        TARGETS,
        VERSION,
        PackageError,
        _FULL_COMMIT,
        _canonical_json,
        _check_paths,
        _readme_package_paths,
        _sha256,
        README_JA_PATH,
        installed_operator,
        provenance_path,
    )
except ImportError:  # pragma: no cover - exercised by the command-line entry point
    from operator_smoke import check_operators
    from package_factory import (
        CLAUDE_MARKETPLACE,
        CLAUDE_PLUGIN,
        CODEX_MARKETPLACE,
        CODEX_PLUGIN,
        FORMAL_TEST_SUPPORT_PATHS,
        OPENCODE_SKILLS,
        OPENCODE_VERSION,
        OPERATOR_PATHS,
        SKILLS,
        TARGETS,
        VERSION,
        PackageError,
        _FULL_COMMIT,
        _canonical_json,
        _check_paths,
        _readme_package_paths,
        _sha256,
        README_JA_PATH,
        installed_operator,
        provenance_path,
    )


MARKETPLACE = "factory"
# Releases up to 0.17 registered the marketplace under the second name.
KNOWN_MARKETPLACES = (MARKETPLACE, "dark-factory")


class SmokeError(ValueError):
    """Raised when a ZIP or isolated CLI install does not pass smoke checks."""


_LEAN_ROOT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_REQUIRED_FORMAL_ROOTS = {
    "OrderModel",
    "OrderInvariant",
    "RecipeApproval",
    "ReviewVerdicts",
    "SelfHostPolicy",
    "StageGate",
    "BusinessRules",
    "ChangeRisk",
}


def _formal_library_paths(lakefile: bytes) -> set[str]:
    try:
        config = tomllib.loads(lakefile.decode("utf-8", "strict"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise SmokeError("Formal lakefile is not valid UTF-8 TOML") from exc
    libraries = config.get("lean_lib")
    if not isinstance(libraries, list) or not libraries:
        raise SmokeError("Formal lakefile must declare at least one Lean library")
    roots: set[str] = set()
    for library in libraries:
        declared = library.get("roots") if isinstance(library, dict) else None
        if not isinstance(declared, list) or not declared:
            raise SmokeError("Every formal Lean library must declare its roots")
        for root in declared:
            if not isinstance(root, str) or not _LEAN_ROOT.fullmatch(root):
                raise SmokeError("Formal lakefile contains an invalid Lean root")
            roots.add(root)
    missing_roots = sorted(_REQUIRED_FORMAL_ROOTS - roots)
    if missing_roots:
        raise SmokeError(f"Formal lakefile omits mandatory Lean roots: {missing_roots}")
    return {f"formal/{root.replace('.', '/')}.lean" for root in roots}


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SmokeError(f"Could not read JSON: {path}") from exc
    if not isinstance(value, dict):
        raise SmokeError(f"JSON root must be an object: {path}")
    return value


def _validate_identity(
    metadata: dict[str, Any],
    *,
    target: str,
    zip_bytes: bytes,
    expected_source_commit: str | None,
    previous: bool = False,
) -> list[dict[str, Any]]:
    if metadata.get("schema_version") != 1:
        raise SmokeError("Unsupported provenance schema version")
    if metadata.get("target") != target:
        raise SmokeError("Provenance target does not match the requested target")
    version = metadata.get("version")
    if previous:
        if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise SmokeError("The previous package must have a release version")
    elif version != VERSION:
        raise SmokeError(f"Package version must be {VERSION}")
    source = metadata.get("source_commit")
    if not isinstance(source, str) or not _FULL_COMMIT.fullmatch(source):
        raise SmokeError("Provenance source commit is missing or not a full commit ID")
    if expected_source_commit is not None:
        if not _FULL_COMMIT.fullmatch(expected_source_commit) or source != expected_source_commit.lower():
            raise SmokeError("Package source commit does not match the expected commit")
    if metadata.get("zip_sha256") != _sha256(zip_bytes):
        raise SmokeError("ZIP SHA-256 does not match detached provenance")
    members = metadata.get("members")
    if not isinstance(members, list) or not members:
        raise SmokeError("Provenance member list is missing or empty")
    for member in members:
        if not isinstance(member, dict) or set(member) != {"path", "mode", "size", "sha256"}:
            raise SmokeError("Provenance contains an invalid member record")
        if (
            not isinstance(member["path"], str)
            or member["mode"] not in {"100644", "100755"}
            or not isinstance(member["size"], int)
            or member["size"] < 0
            or not isinstance(member["sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", member["sha256"])
        ):
            raise SmokeError("Provenance contains invalid member metadata")
    names = [member["path"] for member in members]
    try:
        _check_paths(names)
    except PackageError as exc:
        raise SmokeError(str(exc)) from exc
    if names != sorted(names):
        raise SmokeError("Provenance members must be sorted by path")
    if _canonical_json(metadata) != _canonical_json({
        "schema_version": metadata.get("schema_version"),
        "target": metadata.get("target"),
        "version": metadata.get("version"),
        "source_commit": metadata.get("source_commit"),
        "zip_sha256": metadata.get("zip_sha256"),
        "members": metadata.get("members"),
    }):
        raise SmokeError("Provenance has unexpected fields")
    return members


def _validate_archive_manifests(contents: dict[str, bytes], target: str, version: str) -> None:
    plugin_path = CLAUDE_PLUGIN if target == "claude-code" else CODEX_PLUGIN
    try:
        manifest = json.loads(contents[plugin_path].decode("utf-8"))
        runtime_manifest = json.loads(contents[CODEX_PLUGIN].decode("utf-8"))
    except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SmokeError("ZIP is missing valid plugin manifests") from exc
    if not isinstance(manifest, dict) or not isinstance(runtime_manifest, dict):
        raise SmokeError("Plugin manifests must be JSON objects")
    if (
        manifest.get("name") != "factory"
        or manifest.get("version") != version
        or not isinstance(manifest.get("description"), str)
        or not manifest.get("description")
        or runtime_manifest.get("name") != "factory"
        or runtime_manifest.get("version") != version
        or runtime_manifest.get("$schema") != "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
    ):
        raise SmokeError("Plugin manifest identity or version is invalid")
    if target == "opencode":
        if {CODEX_MARKETPLACE, CLAUDE_MARKETPLACE, CLAUDE_PLUGIN}.intersection(contents):
            raise SmokeError("OpenCode skills must not include marketplace or Claude manifests")
        return
    marketplace_path = CODEX_MARKETPLACE if target == "codex" else CLAUDE_MARKETPLACE
    try:
        marketplace = json.loads(contents[marketplace_path].decode("utf-8"))
    except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SmokeError("ZIP is missing a valid marketplace manifest") from exc
    if not isinstance(marketplace, dict):
        raise SmokeError("Marketplace manifest must be a JSON object")
    plugins = marketplace.get("plugins")
    if not isinstance(plugins, list) or len(plugins) != 1 or not isinstance(plugins[0], dict):
        raise SmokeError("Marketplace must expose exactly one Factory plugin")
    entry = plugins[0]
    if entry.get("name") != "factory":
        raise SmokeError("Marketplace plugin name is not factory")
    if target == "codex":
        if CLAUDE_MARKETPLACE in contents or CLAUDE_PLUGIN in contents:
            raise SmokeError("Codex target must not include Claude Code manifests")
        source = entry.get("source")
        if (
            marketplace.get("name") != MARKETPLACE
            or not isinstance(source, dict)
            or source.get("source") != "local"
            or source.get("path") != "./plugins/factory"
        ):
            raise SmokeError("Codex marketplace does not use its packaged relative plugin path")
    else:
        if CODEX_MARKETPLACE in contents:
            raise SmokeError("Claude Code target must not include the Codex marketplace")
        owner = marketplace.get("owner")
        if (
            marketplace.get("name") != MARKETPLACE
            or not isinstance(owner, dict)
            or not isinstance(owner.get("name"), str)
            or entry.get("source") != "./plugins/factory"
            or entry.get("version") != version
        ):
            raise SmokeError("Claude marketplace does not use its packaged relative plugin path")


def _read_archive(
    zip_path: Path,
    *,
    target: str,
    expected_source_commit: str | None = None,
    previous: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, bytes]]:
    """Check the detached identity and every member before anything is extracted."""
    if target not in TARGETS:
        raise SmokeError(f"Target must be one of: {', '.join(TARGETS)}")
    sidecar = provenance_path(zip_path)
    try:
        zip_bytes = zip_path.read_bytes()
        sidecar_bytes = sidecar.read_bytes()
        metadata = json.loads(sidecar_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SmokeError("ZIP or detached provenance is missing or invalid") from exc
    if not isinstance(metadata, dict) or _canonical_json(metadata) != sidecar_bytes:
        raise SmokeError("Detached provenance must be canonical JSON")
    expected_members = _validate_identity(
        metadata,
        target=target,
        zip_bytes=zip_bytes,
        expected_source_commit=expected_source_commit,
        previous=previous,
    )
    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            try:
                _check_paths(names)
            except PackageError as exc:
                raise SmokeError(str(exc)) from exc
            expected_names = [member["path"] for member in expected_members]
            if names != expected_names:
                raise SmokeError("ZIP member order or paths differ from detached provenance")
            if archive.testzip() is not None:
                raise SmokeError("ZIP CRC check failed")
            contents: dict[str, bytes] = {}
            for info, member in zip(infos, expected_members, strict=True):
                if info.is_dir() or info.flag_bits & 0x1:
                    raise SmokeError(f"Directory or encrypted member is not allowed: {info.filename}")
                mode = (info.external_attr >> 16) & 0xFFFF
                if not stat.S_ISREG(mode) or mode not in {0o100644, 0o100755}:
                    raise SmokeError(f"Unsupported ZIP file mode: {info.filename}")
                if f"{mode:o}" != member["mode"]:
                    raise SmokeError(f"ZIP mode differs from provenance: {info.filename}")
                if info.compress_type != zipfile.ZIP_STORED:
                    raise SmokeError(f"Unexpected compression method: {info.filename}")
                data = archive.read(info)
                if len(data) != member["size"] or _sha256(data) != member["sha256"]:
                    raise SmokeError(f"ZIP member digest differs from provenance: {info.filename}")
                contents[info.filename] = data
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        if isinstance(exc, SmokeError):
            raise
        raise SmokeError("Could not safely read ZIP") from exc
    return metadata, expected_members, contents


def _packaged_skills(contents: dict[str, bytes]) -> set[str]:
    pattern = re.compile(r"plugins/factory/skills/([^/]+)/SKILL\.md")
    return {match.group(1) for name in contents if (match := pattern.fullmatch(name))}


def _previous_marketplace(contents: dict[str, bytes], target: str) -> str:
    """Read the older package's marketplace name; it becomes a CLI argument, so only known names pass."""
    path = CODEX_MARKETPLACE if target == "codex" else CLAUDE_MARKETPLACE
    try:
        name = json.loads(contents[path].decode("utf-8"))["name"]
    except (KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SmokeError("The previous package is missing a valid marketplace manifest") from exc
    if name not in KNOWN_MARKETPLACES:
        raise SmokeError("The previous package has an unknown marketplace name")
    return name


# claude.ai refuses a plugin with a top-level bin/, so only older archives use this.
_BIN_LAUNCHER = "bin/factory"


def inspect_previous_package(zip_path: Path, *, target: str) -> dict[str, Any]:
    """Inspect an older release, which has other required files than this version."""
    metadata, members, contents = _read_archive(zip_path, target=target, previous=True)
    if target == "opencode":
        # OpenCode has no legacy archives predating the versioned skill layout.
        launcher = "launcher/factory"
        if f"plugins/factory/{launcher}" not in contents:
            launcher = _BIN_LAUNCHER  # releases up to 0.18.8
        return _inspect_contents(metadata, members, contents, require_license=False, launcher=launcher)
    if not _packaged_skills(contents):
        raise SmokeError("The previous package has no Factory skills")
    return {"version": metadata["version"], "source_commit": metadata["source_commit"],
            "zip_sha256": metadata["zip_sha256"], "members": members, "contents": contents,
            "marketplace": _previous_marketplace(contents, target)}


def inspect_package(
    zip_path: Path,
    *,
    target: str,
    expected_source_commit: str | None = None,
) -> dict[str, Any]:
    """Fully inspect the archive and detached identity without extracting files."""
    metadata, expected_members, contents = _read_archive(
        zip_path, target=target, expected_source_commit=expected_source_commit
    )
    return _inspect_contents(metadata, expected_members, contents)


def _opencode_skill(
    contents: dict[str, bytes], skill: str, launcher: str = "launcher/factory"
) -> tuple[str, str]:
    """Read the two plain frontmatter fields emitted by the OpenCode packager."""
    try:
        text = contents[f"plugins/factory/skills/{skill}/SKILL.md"].decode("utf-8")
    except (KeyError, UnicodeDecodeError) as exc:
        raise SmokeError(f"Invalid OpenCode skill: {skill}") from exc
    match = re.fullmatch(
        rf"---\nname: {re.escape(skill)}\ndescription: ([^\n]+)\n---\n(.*)", text, re.DOTALL
    )
    if not match or not match[1].strip() or "OpenCode" not in match[2] or f"../../{launcher}" not in match[2]:
        raise SmokeError(f"Invalid OpenCode skill format or launcher: {skill}")
    # The skill API returns the entire body following the frontmatter line.
    return match[1].strip(), match[2]


def _inspect_contents(
    metadata: dict[str, Any], expected_members: list[dict[str, Any]], contents: dict[str, bytes],
    *, require_license: bool = True, launcher: str = "launcher/factory",
) -> dict[str, Any]:
    target = metadata["target"]
    skills = OPENCODE_SKILLS if target == "opencode" else SKILLS
    skill_paths = {f"plugins/factory/skills/{skill}/SKILL.md" for skill in skills}
    required = {
        CODEX_PLUGIN,
        *OPERATOR_PATHS,
        *(f"plugins/factory/{path}" for path in OPERATOR_PATHS),
        "README.md",
        "formal/lakefile.toml",
        "formal/lean-toolchain",
        *FORMAL_TEST_SUPPORT_PATHS,
        "plugins/factory/factory/clarification.py",
        "plugins/factory/factory/codekb.py",
        "plugins/factory/factory/codekb_draft.py",
        "plugins/factory/factory/storage.py",
        "plugins/factory/factory/scaffold.py",
        "plugins/factory/factory/conditions.py",
        "plugins/factory/factory/expectations.py",
        "plugins/factory/factory/improvements.py",
        "plugins/factory/factory/interventions.py",
        "plugins/factory/factory/knowledge_trace.py",
        "plugins/factory/factory/retrospective.py",
        "plugins/factory/factory/split_trace.py",
        "plugins/factory/factory/domain_knowledge.py",
        "plugins/factory/factory/issue_refine.py",
        "plugins/factory/factory/publish.py",
        "plugins/factory/factory/pr_status.py",
        "plugins/factory/factory/queue_dispatch.py",
        "plugins/factory/factory/risk.py",
        f"plugins/factory/{launcher}",
        "plugins/factory/factory/__init__.py",
        "plugins/factory/factory/__main__.py",
        *skill_paths,
    }
    if target == "codex":
        required.add(CODEX_MARKETPLACE)
    elif target == "claude-code":
        required.update((CLAUDE_MARKETPLACE, CLAUDE_PLUGIN))
    if require_license:
        # Builds made before the license was added remain valid upgrade sources.
        required.update(("LICENSE", "plugins/factory/LICENSE"))
    missing = sorted(required - set(contents))
    if missing:
        raise SmokeError(f"ZIP is missing required package members: {missing}")
    if target == "opencode":
        # OpenCode also discovers flat Markdown and nested SKILL.md files.
        if {p for p in contents if p.startswith("plugins/factory/skills/")} != skill_paths:
            raise SmokeError("OpenCode package has unexpected skill files")
    modes = {member["path"]: member["mode"] for member in expected_members}
    try:
        for path in OPERATOR_PATHS:
            installed = f"plugins/factory/{path}"
            if contents[installed] != installed_operator(contents[path]) or modes[installed] != modes[path]:
                raise SmokeError(f"Installed operator differs from the archive script: {path}")
        linked_docs = set(
            _readme_package_paths(contents["README.md"], contents.get(README_JA_PATH))
        )
    except PackageError as exc:
        raise SmokeError(str(exc)) from exc
    missing_guides = sorted(linked_docs - set(contents))
    if missing_guides:
        raise SmokeError(f"README links to missing packaged guides: {missing_guides}")
    missing_formal = sorted(_formal_library_paths(contents["formal/lakefile.toml"]) - set(contents))
    if missing_formal:
        raise SmokeError(f"ZIP is missing formal Lean roots declared by lakefile.toml: {missing_formal}")
    python_modules = sorted(
        name for name in contents
        if name.startswith("plugins/factory/factory/") and name.endswith(".py")
    )
    if not python_modules:
        raise SmokeError("ZIP has no Factory Python modules")
    entry = f"plugins/factory/{launcher}"
    if modes[entry] != "100755" or not contents[entry].startswith(b"#!"):
        raise SmokeError("Factory launcher must be an executable script")
    for skill in skills:
        if target == "opencode":
            _opencode_skill(contents, skill, launcher)
            continue
        skill_path = f"plugins/factory/skills/{skill}/SKILL.md"
        try:
            text = contents[skill_path].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SmokeError(f"Skill is not valid UTF-8: {skill_path}") from exc
        frontmatter = text.split("---", 2)
        if len(frontmatter) != 3 or f"name: {skill}" not in frontmatter[1] or "description:" not in frontmatter[1]:
            raise SmokeError(f"Skill frontmatter is incomplete: {skill_path}")
    _validate_archive_manifests(contents, target, metadata["version"])
    return {
        "target": target,
        "version": metadata["version"],
        "source_commit": metadata["source_commit"],
        "zip_sha256": metadata["zip_sha256"],
        "files": len(contents),
        "skills": list(skills),
        "python_modules": python_modules,
        "members": expected_members,
        "contents": contents,
        "launcher": launcher,
    }


def _checks_file_modes() -> bool:
    """Windows has no POSIX modes; stat reports made-up values there."""
    return os.name == "posix"


def verify_loaded_payload(package: dict[str, Any], plugin_root: Path) -> int:
    """Compare every installed plugin byte and mode with the inspected ZIP."""
    prefix = "plugins/factory/"
    members = package.get("members")
    contents = package.get("contents")
    if not isinstance(members, list) or not isinstance(contents, dict):
        raise SmokeError("Inspected package member data is required")
    expected: dict[str, dict[str, Any]] = {}
    for member in members:
        archive_path = member["path"]
        if archive_path.startswith(prefix):
            expected[archive_path[len(prefix):]] = member
    if not expected:
        raise SmokeError("Archive has no installed plugin payload")
    root = plugin_root.resolve(strict=True)
    for relative, member in expected.items():
        path = root / PurePosixPath(relative)
        if path.is_symlink():
            raise SmokeError(f"Installed plugin path is a symlink: {relative}")
        try:
            resolved = path.resolve(strict=True)
            resolved.relative_to(root)
            if not resolved.is_file():
                raise SmokeError(f"Installed plugin member is not a regular file: {relative}")
            data = resolved.read_bytes()
            mode = stat.S_IMODE(resolved.stat().st_mode)
        except (OSError, RuntimeError, ValueError) as exc:
            raise SmokeError(f"Could not verify installed plugin member: {relative}") from exc
        expected_mode = int(member["mode"], 8) & 0o777
        if data != contents[member["path"]] or (_checks_file_modes() and mode != expected_mode):
            raise SmokeError(f"Installed plugin bytes or mode differ from ZIP: {relative}")
    actual: set[str] = set()
    for path in root.rglob("*"):
        if path.is_symlink():
            raise SmokeError(f"Installed plugin contains an unexpected symlink: {path.name}")
        if path.is_file():
            actual.add(path.relative_to(root).as_posix())
    if actual != set(expected):
        raise SmokeError(
            f"Installed plugin inventory differs from ZIP: missing={sorted(set(expected) - actual)}, "
            f"extra={sorted(actual - set(expected))}"
        )
    return len(expected)


def extract_validated(package: dict[str, Any], destination: Path) -> Path:
    """Extract only a previously inspected archive into an empty directory."""
    if destination.is_symlink():
        raise SmokeError("Extraction destination must not be a symlink")
    if destination.exists():
        if not destination.is_dir() or any(destination.iterdir()):
            raise SmokeError("Extraction destination must be empty")
    else:
        destination.mkdir(parents=True)
    root = destination.resolve()
    contents = package.get("contents")
    members = package.get("members")
    if not isinstance(contents, dict) or not isinstance(members, list):
        raise SmokeError("Package must be inspected before extraction")
    try:
        for member in members:
            relative = PurePosixPath(member["path"])
            target_path = root.joinpath(*relative.parts)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            if not target_path.resolve(strict=False).is_relative_to(root):
                raise SmokeError(f"Extraction path escaped destination: {member['path']}")
            with target_path.open("xb") as stream:
                stream.write(contents[member["path"]])
            os.chmod(target_path, 0o755 if member["mode"] == "100755" else 0o644)
    except OSError as exc:
        raise SmokeError("Could not extract inspected package") from exc
    return root


def _minimal_env(home: Path, target: str) -> dict[str, str]:
    temporary = home / "tmp"
    temporary.mkdir()
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "TMPDIR": str(temporary),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "TERM": "dumb",
        "CI": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        "CODEX_DISABLE_AUTO_UPDATE": "1",
    }
    if os.name == "nt":
        # Without these, Windows programs fail to start or use the real profile.
        for key in ("SystemRoot", "SystemDrive", "ComSpec", "PATHEXT"):
            if key in os.environ:
                env[key] = os.environ[key]
        env.update({
            "USERPROFILE": str(home),
            "APPDATA": str(home / "AppData/Roaming"),
            "LOCALAPPDATA": str(home / "AppData/Local"),
            "TEMP": str(temporary),
            "TMP": str(temporary),
        })
        for key in ("APPDATA", "LOCALAPPDATA"):
            Path(env[key]).mkdir(parents=True, exist_ok=True)
    for key in ("XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        Path(env[key]).mkdir(parents=True, exist_ok=True)
    if target == "codex":
        env["CODEX_HOME"] = str(home / ".codex")
        Path(env["CODEX_HOME"]).mkdir()
    elif target == "claude-code":
        env["CLAUDE_CONFIG_DIR"] = str(home / ".claude")
        Path(env["CLAUDE_CONFIG_DIR"]).mkdir()
    return env


def _run(command: list[str], env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    if os.name == "nt":  # npm installs the CLIs as .cmd files
        command = [shutil.which(command[0], path=env["PATH"]) or command[0], *command[1:]]
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SmokeError(f"Could not complete isolated CLI command: {command[0]}") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()[-2000:]
        raise SmokeError(f"Isolated CLI command failed ({result.returncode}): {detail}")
    return result


def _json_from_result(result: subprocess.CompletedProcess[str]) -> Any:
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        return None
    for line in reversed(lines):
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def _walk_json(value: Any):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_json(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_json(child)


def _factory_plugin_record(listing: Any, expected: str | None = None) -> dict[str, Any] | None:
    """Return the only Factory record under any known marketplace name; with several, none says what is loaded."""
    records, names = [], []
    for value in _walk_json(listing):
        plugin_id = value.get("pluginId") or value.get("id")
        name = value.get("name")
        marketplace = value.get("marketplaceName") or value.get("marketplace")
        found = next((
            known for known in KNOWN_MARKETPLACES
            if plugin_id == f"factory@{known}" or (name == "factory" and marketplace == known)
        ), None)
        if found:
            records.append(value)
            names.append(found)
    if len(records) > 1:
        raise SmokeError(f"The native CLI lists {len(records)} Factory plugin records; expected one")
    if records and expected is not None and names[0] != expected:
        raise SmokeError(f"The native CLI lists Factory under {names[0]}; expected {expected}")
    return records[0] if records else None


def _plugin_enabled(listing: Any) -> bool | None:
    record = _factory_plugin_record(listing)
    enabled = None if record is None else record.get("enabled")
    return enabled if isinstance(enabled, bool) else None


def _require_enabled(cli: str, listing: Any, output: str) -> bool:
    """Accept only an explicit true; a response without the state proves nothing."""
    enabled = _plugin_enabled(listing)
    if enabled is not True:
        problem = "is not enabled" if enabled is False else "has no enabled state in the CLI response"
        raise SmokeError(f"{cli}: the installed Factory plugin {problem}; observed list={output.strip()[-2000:]}")
    return enabled


def _verify_source_folder(record: dict[str, Any], package: dict[str, Any], env: dict[str, str]) -> str | None:
    """Claude Code may load a local plugin from this folder instead of the installed copy."""
    folder = record.get("readFromFolder")
    if folder is None:
        return None
    if not isinstance(folder, str) or not folder:
        raise SmokeError("Claude Code reported an invalid plugin folder")
    path = Path(folder).resolve()
    if Path(env["HOME"]).resolve().parent not in path.parents:
        raise SmokeError("Claude Code reads the plugin from a folder outside the temporary profile")
    try:
        verify_loaded_payload(package, path)
    except OSError as exc:
        raise SmokeError("Claude Code reads the plugin from a folder that cannot be verified") from exc
    return folder


def _reported_install_path(record: dict[str, Any]) -> Path | None:
    for key in ("installedPath", "installPath"):
        value = record.get(key)
        if isinstance(value, str) and value:
            return Path(value)
    return None


def _assert_installed_path(reported: Path | None, discovered: Path) -> None:
    if reported is None:
        raise SmokeError("Native CLI did not report the installed plugin path")
    try:
        if reported.resolve(strict=True) != discovered.resolve(strict=True):
            raise SmokeError("Native CLI installed path differs from the inspected plugin path")
    except (OSError, RuntimeError) as exc:
        raise SmokeError("Native CLI installed path cannot be resolved") from exc


def _find_installed_plugin(
    config_root: Path, target: str, *, version: str = VERSION, expected_skills: set[str] | None = None
) -> Path:
    expected_skills = set(SKILLS) if expected_skills is None else expected_skills
    candidates: list[Path] = []
    if not config_root.exists():
        raise SmokeError("Isolated CLI config directory was not created")
    for manifest_path in config_root.rglob("plugin.json"):
        try:
            manifest = _read_json(manifest_path)
        except SmokeError:
            continue
        if manifest.get("name") != "factory" or manifest.get("version") != version:
            continue
        plugin_root = manifest_path.parent.parent if manifest_path.parent.name == ".claude-plugin" else manifest_path.parent
        if any((plugin_root / "plugins/factory" / name).exists() for name in ("launcher/factory", _BIN_LAUNCHER)):
            # A repository-root manifest is not the loaded plugin root.
            continue
        skills = {path.parent.name for path in plugin_root.glob("skills/*/SKILL.md")}
        if skills == expected_skills:
            candidates.append(plugin_root.resolve())
    unique = sorted(set(candidates))
    if len(unique) != 1:
        raise SmokeError(f"Expected one installed Factory plugin, found {len(unique)}")
    if target == "codex":
        loaded_manifest = unique[0] / "plugin.json"
    else:
        loaded_manifest = unique[0] / ".claude-plugin/plugin.json"
    if not loaded_manifest.is_file():
        raise SmokeError("Installed plugin manifest is not at the expected loaded path")
    return unique[0]


def _cli_version(binary: str, env: dict[str, str], cwd: Path) -> str:
    result = _run([binary, "--version"], env, cwd)
    return (result.stdout or result.stderr).strip().splitlines()[0]


def _python_version(binary: str, env: dict[str, str], cwd: Path) -> tuple[int, int, int]:
    result = _run(
        [binary, "-I", "-S", "-B", "-c", "import sys; print('.'.join(map(str, sys.version_info[:3])))"],
        env,
        cwd,
    )
    try:
        return tuple(int(part) for part in result.stdout.strip().split(".", 2))  # type: ignore[return-value]
    except ValueError as exc:
        raise SmokeError(f"Could not parse Python version from {binary}") from exc


def _fallback_launcher_env(
    env: dict[str, str], cwd: Path
) -> tuple[dict[str, str], tuple[int, int, int]] | str:
    """Put a pre-3.12 system Python first so self-host proves its safe re-exec.

    Return the reason instead when this system has no older Python to start from.
    """
    if os.name != "posix":
        return "the launcher starts with an explicit interpreter on this platform"
    initial_python = Path("/usr/bin/python3")
    if not initial_python.is_file():
        return "/usr/bin/python3 is unavailable"
    initial_version = _python_version(str(initial_python), env, cwd)
    if initial_version >= (3, 12, 0):
        return "the system Python is already 3.12 or newer"
    supported_dirs: list[str] = []
    host_path = os.environ.get("PATH", "")
    for name in ("python3.14", "python3.12"):
        candidate = shutil.which(name, path=host_path)
        if candidate:
            version = _python_version(candidate, env, cwd)
            if version[:2] == tuple(map(int, name.removeprefix("python").split("."))):
                directory = str(Path(candidate).resolve().parent)
                if directory not in supported_dirs:
                    supported_dirs.append(directory)
    if not supported_dirs:
        raise SmokeError("Cannot exercise launcher fallback: no trusted Python 3.14 or 3.12 is installed")
    entries = ["/usr/bin", "/bin", *supported_dirs]
    launcher_env = dict(env)
    launcher_env["PATH"] = os.pathsep.join(dict.fromkeys(entries))
    return launcher_env, initial_version


def _verify_self_host_identity(result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    identity = _json_from_result(result)
    if not isinstance(identity, dict) or not re.fullmatch(
        r"[0-9a-f]{64}", str(identity.get("runner_sha256", ""))
    ):
        raise SmokeError("Self-host identity did not return a valid runner_sha256")
    python = identity.get("python")
    if not isinstance(python, dict):
        raise SmokeError("Self-host identity omitted its Python environment record")
    version_text = python.get("python_version")
    if not isinstance(version_text, str):
        raise SmokeError("Self-host identity omitted Python version")
    match = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?", version_text)
    if match is None or tuple(int(part or 0) for part in match.groups()) < (3, 12, 0):
        raise SmokeError("Self-host launcher did not use Python 3.12 or newer")
    for key in ("isolated", "no_site", "dont_write_bytecode"):
        if python.get(key) is not True:
            raise SmokeError(f"Self-host identity did not confirm {key}=true")
    return identity


def _verify_loaded_payload(package: dict[str, Any], plugin_root: Path) -> int:
    return verify_loaded_payload(package, plugin_root)


def _verify_installed_runner(
    package: dict[str, Any],
    plugin_root: Path,
    env: dict[str, str],
    cwd: Path,
) -> dict[str, Any]:
    byte_count = _verify_loaded_payload(package, plugin_root)
    launcher = plugin_root / "launcher/factory"
    # Windows cannot start a script by its shebang line.
    command = [str(launcher)] if os.name == "posix" else [sys.executable, "-I", "-S", "-B", str(launcher)]
    help_result = _run([*command, "--help"], env, cwd)
    if "usage:" not in help_result.stdout.casefold():
        raise SmokeError("Installed launcher --help output did not contain usage")
    fallback = _fallback_launcher_env(env, cwd)
    exercised = not isinstance(fallback, str)
    identity_result = _run([*command, "self-host", "identity"], fallback[0] if exercised else env, cwd)
    identity = _verify_self_host_identity(identity_result)
    verified = {
        "installed_file_count": byte_count,
        "installed_bytes_verified": True,
        "installed_modes_verified": _checks_file_modes(),
        "launcher_help_exit_code": help_result.returncode,
        "runner_identity": identity,
    }
    if not exercised:
        return {**verified, "fallback": "not_exercised", "fallback_reason": fallback}
    original_version = fallback[1]
    actual_version = tuple(
        int(part) for part in identity["python"]["python_version"].split(".", 2)
    )
    if original_version >= actual_version:
        raise SmokeError("Launcher identity did not demonstrate fallback to a newer Python")
    return {
        **verified,
        "fallback": "exercised",
        "fallback_from_python": ".".join(map(str, original_version)),
        "fallback_to_python": ".".join(map(str, actual_version)),
    }


def _installed_state(
    listing: Any, install_path: Path | None, config_root: Path, target: str, package: dict[str, Any]
) -> dict[str, Any]:
    """Confirm the older release is what the CLI has loaded before the update."""
    record = _factory_plugin_record(listing, package["marketplace"])
    if record is None or record.get("version") != package["version"]:
        raise SmokeError("Native CLI did not list the previous Factory version")
    enabled = _require_enabled("Previous Factory version", listing, json.dumps(record))
    loaded = _find_installed_plugin(
        config_root, target, version=package["version"], expected_skills=_packaged_skills(package["contents"])
    )
    _assert_installed_path(install_path or _reported_install_path(record), loaded)
    return {
        "version": package["version"],
        "source_commit": package["source_commit"],
        "zip_sha256": package["zip_sha256"],
        "marketplace": package["marketplace"],
        "enabled": enabled,
        "loaded_path": str(loaded),
        "installed_file_count": verify_loaded_payload(package, loaded),
    }


def _release_number(version: str) -> tuple[int, ...]:
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version):
        raise SmokeError("Release version must contain only numbers and dots")
    return tuple(map(int, version.split(".")))


def _replace_marketplace(package: dict[str, Any], marketplace_root: Path) -> None:
    """Update the registered marketplace in place, as a checkout update would."""
    shutil.rmtree(marketplace_root)
    extract_validated(package, marketplace_root)


def _payload_matches(package: dict[str, Any], versions: Path) -> bool:
    """Tell whether the installed copy of this version already has the new bytes."""
    try:
        verify_loaded_payload(package, versions / package["version"])
    except (OSError, SmokeError):
        return False
    return True


def _plugin_members(package: dict[str, Any]) -> set[tuple[str, str, Any]]:
    return {
        (member["path"], member["sha256"], member["mode"])
        for member in package["members"] if member["path"].startswith("plugins/factory/")
    }


def _reinstall_marketplace(
    binary: str, remove_plugin: list[str], package: dict[str, Any], previous: dict[str, Any],
    marketplace_root: Path, env: dict[str, str], workdir: Path,
) -> None:
    """Follow the published steps for a renamed marketplace: remove the old one, then add the new one."""
    old = previous["marketplace"]
    _run([binary, "plugin", *remove_plugin], env, workdir)
    _run([binary, "plugin", "marketplace", "remove", old], env, workdir)
    _replace_marketplace(package, marketplace_root)
    _run([binary, "plugin", "marketplace", "add", str(marketplace_root),
          *(["--scope", "user"] if "CLAUDE_CONFIG_DIR" in env else [])], env, workdir)
    listed = _run([binary, "plugin", "marketplace", "list"], env, workdir).stdout
    if re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(old)}(?![A-Za-z0-9_.-])", listed):
        raise SmokeError(f"The native CLI still lists the old marketplace {old}")


def _upgrade_record(before: dict[str, Any], loaded: Path) -> dict[str, Any]:
    old_path = Path(before["loaded_path"])
    renamed = before["marketplace"] != MARKETPLACE
    return {
        "from": before,
        "same_version": before["version"] == VERSION,
        # With the same name, this tool registers it once and replaces its files without asking the CLI.
        "marketplace": {"name": MARKETPLACE, "previous_name": before["marketplace"],
                        "registered_again": renamed, "observed_from_cli": renamed},
        # A copy the CLI keeps is harmless while it is not the loaded path.
        "previous_copy_remains": old_path != loaded and old_path.exists(),
        "loaded_path_changed": old_path != loaded,
    }


def _install_codex(
    binary: str,
    marketplace_root: Path,
    home: Path,
    workdir: Path,
    package: dict[str, Any],
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    env = _minimal_env(home, "codex")
    codex_home = Path(env["CODEX_HOME"])
    version = _cli_version(binary, env, workdir)
    add_market = _run([binary, "plugin", "marketplace", "add", str(marketplace_root)], env, workdir)
    before = None
    if previous is not None:
        old_id = f"factory@{previous['marketplace']}"
        old_record = _json_from_result(
            _run([binary, "plugin", "add", old_id, "--json"], env, workdir)
        )
        old_listing = _json_from_result(
            _run([binary, "plugin", "list", "--available", "--json"], env, workdir)
        )
        old_path = _reported_install_path(old_record) if isinstance(old_record, dict) else None
        before = _installed_state(old_listing, old_path, codex_home, "codex", previous)
        if previous["marketplace"] == MARKETPLACE:
            _replace_marketplace(package, marketplace_root)
        else:
            _reinstall_marketplace(binary, ["remove", old_id], package, previous, marketplace_root, env, workdir)
    add_plugin = _run([binary, "plugin", "add", f"factory@{MARKETPLACE}", "--json"], env, workdir)
    list_result = _run([binary, "plugin", "list", "--available", "--json"], env, workdir)
    listing = _json_from_result(list_result)
    install_record = _json_from_result(add_plugin)
    plugin_record = _factory_plugin_record(listing, MARKETPLACE)
    if not isinstance(install_record, dict) or plugin_record is None:
        raise SmokeError("Codex CLI did not return the installed Factory record")
    if plugin_record.get("version") != VERSION:
        raise SmokeError("Codex CLI lists a different Factory package version")
    loaded = _find_installed_plugin(codex_home, "codex")
    _assert_installed_path(_reported_install_path(install_record), loaded)
    enabled = _require_enabled("Codex", listing, list_result.stdout)
    runner = _verify_installed_runner(package, loaded, env, workdir)
    cli_visible = sorted(path.parent.name for path in loaded.glob("skills/*/SKILL.md"))
    return {
        "cli_version": version,
        "marketplace_result": add_market.stdout.strip(),
        "install_result": add_plugin.stdout.strip(),
        "list_result": list_result.stdout.strip(),
        "loaded_path": str(loaded),
        "enabled": enabled,
        "skills": sorted(path.parent.name for path in loaded.glob("skills/*/SKILL.md")),
        "cli_visible_skills": cli_visible,
        "skill_visibility_evidence": "Codex CLI list confirms the plugin is installed and enabled; its reported installedPath contains the configured SKILL.md files.",
        **runner,
        **({"upgrade": _upgrade_record(before, loaded)} if before else {}),
    }


def _listed_skills(details: str) -> list[str]:
    """Return configured skills named as whole tokens, so issue-refine is not issue."""
    text = details.casefold()
    return sorted(
        skill
        for skill in SKILLS
        if re.search(rf"(?<![a-z0-9_-]){re.escape(skill)}(?![a-z0-9_-])", text)
    )


def _install_claude(
    binary: str,
    marketplace_root: Path,
    home: Path,
    workdir: Path,
    package: dict[str, Any],
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    env = _minimal_env(home, "claude-code")
    config_root = Path(env["CLAUDE_CONFIG_DIR"])
    version = _cli_version(binary, env, workdir)
    add_market = _run(
        [binary, "plugin", "marketplace", "add", str(marketplace_root), "--scope", "user", "--json"],
        env,
        workdir,
    )
    old_id = f"factory@{previous['marketplace'] if previous else MARKETPLACE}"
    add_plugin = _run(
        [binary, "plugin", "install", old_id, "--scope", "user", "--yes", "--json"],
        env,
        workdir,
    )
    before = None
    if previous is not None:
        old_listing = _json_from_result(_run([binary, "plugin", "list", "--json"], env, workdir))
        before = _installed_state(old_listing, None, config_root, "claude-code", previous)
        if previous["marketplace"] != MARKETPLACE:
            _reinstall_marketplace(
                binary, ["uninstall", old_id, "--scope", "user", "--yes"], package, previous,
                marketplace_root, env, workdir)
            add_plugin = _run(
                [binary, "plugin", "install", f"factory@{MARKETPLACE}", "--scope", "user", "--yes", "--json"],
                env, workdir)
        else:
            _replace_marketplace(package, marketplace_root)
            _run([binary, "plugin", "marketplace", "update", MARKETPLACE], env, workdir)
            add_plugin = _run([binary, "plugin", "update", old_id, "--scope", "user"], env, workdir)
            before["update_command_output"] = add_plugin.stdout.strip()[-2000:].replace(
                str(home.parent.resolve()), "<temporary>").replace(str(home.parent), "<temporary>")
            before["update_command_replaced_files"] = _payload_matches(package, Path(before["loaded_path"]).parent)
            if previous["version"] == package["version"]:
                # Observed: with an unchanged version the update leaves the installed copy as it was.
                _run([binary, "plugin", "uninstall", old_id, "--scope", "user", "--yes"], env, workdir)
                add_plugin = _run(
                    [binary, "plugin", "install", old_id, "--scope", "user", "--yes", "--json"],
                    env, workdir,
                )
    list_result = _run([binary, "plugin", "list", "--json"], env, workdir)
    listing = _json_from_result(list_result)
    plugin_record = _factory_plugin_record(listing, MARKETPLACE)
    if plugin_record is None or plugin_record.get("version") != VERSION:
        raise SmokeError("Claude Code CLI did not list the expected Factory version")
    loaded = _find_installed_plugin(config_root, "claude-code")
    _assert_installed_path(_reported_install_path(plugin_record), loaded)
    enabled = _require_enabled("Claude Code", listing, list_result.stdout)
    source_folder = _verify_source_folder(plugin_record, package, env)
    details = _run([binary, "plugin", "details", f"factory@{MARKETPLACE}"], env, workdir)
    visible = _listed_skills(details.stdout)
    if visible != sorted(SKILLS):
        raise SmokeError(
            "Claude plugin details did not list all configured Factory skills; observed details="
            + details.stdout.strip()[-2000:]
        )
    runner = _verify_installed_runner(package, loaded, env, workdir)
    return {
        "cli_version": version,
        "marketplace_result": add_market.stdout.strip(),
        "install_result": add_plugin.stdout.strip(),
        "list_result": list_result.stdout.strip(),
        "details_result": details.stdout.strip(),
        "loaded_path": str(loaded),
        "source_folder": source_folder,
        "enabled": enabled,
        "skills": sorted(path.parent.name for path in loaded.glob("skills/*/SKILL.md")),
        "cli_visible_skills": visible,
        **runner,
        **({"upgrade": _upgrade_record(before, loaded)} if before else {}),
    }


_OPENCODE_DISCOVERY_SECONDS = 30.0


class _SkillsPending(SmokeError):
    """Only a valid, incomplete list can be retried during discovery."""


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise SmokeError("OpenCode skill discovery timed out")
    return remaining


def _opencode_processes_supported() -> bool:
    return (
        os.name == "posix"
        and (sys.platform != "darwin" or sys.version_info >= (3, 13))
        and all(hasattr(os, key) for key in (
            "killpg", "waitid", "P_PID", "WEXITED", "WNOHANG", "WNOWAIT", "CLD_EXITED",
        ))
    )


def _opencode_exit(child: subprocess.Popen):
    # Keep the leader's PID reserved until the last signal to its process group.
    status = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    if status is not None and status.si_pid != child.pid:
        raise SmokeError("Could not identify the isolated OpenCode process")
    return status


def _signal_opencode_group(child: subprocess.Popen, sig: int) -> Literal["sent", "absent", "denied_after_exit"]:
    """Distinguish a delivered signal from a group already gone or a Darwin denial."""
    try:
        os.killpg(child.pid, sig)
    except ProcessLookupError as exc:
        if exc.errno == errno.ESRCH:
            return "absent"
        raise
    except PermissionError as exc:
        # Darwin can report EPERM when only the unreaped leader remains.
        # It can also exit between observing a live process and sending TERM.
        if sys.platform == "darwin" and exc.errno == errno.EPERM and _opencode_exit(child) is not None:
            return "denied_after_exit"
        raise
    return "sent"


def _stop_opencode_group(child: subprocess.Popen) -> None:
    term = None
    try:
        running = _opencode_exit(child) is None
        try:
            if running:
                term = _signal_opencode_group(child, signal.SIGTERM)
                grace = time.monotonic() + 2
                while _opencode_exit(child) is None and time.monotonic() < grace:
                    time.sleep(0.02)
        finally:
            # A helper may still be alive. Check ownership before the last
            # signal, even when TERM failed. Preserve any earlier failure.
            _opencode_exit(child)
            kill = _signal_opencode_group(child, signal.SIGKILL)
    finally:
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            raise SmokeError("Could not stop isolated OpenCode process") from None

    # The PID can be reused after wait. Only probe existence from now on.
    # Only a successful KILL with no prior signal failure allows time for
    # helpers to disappear. An absent group must stay absent.
    allow_settle = kill == "sent" and term in (None, "sent")
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            os.killpg(child.pid, 0)
        except ProcessLookupError as exc:
            if exc.errno == errno.ESRCH and time.monotonic() < deadline:
                return
            break
        except PermissionError as exc:
            # On Darwin a killed helper can briefly remain as a zombie.
            # EPERM is never evidence of absence. Keep the original deadline.
            if not allow_settle or sys.platform != "darwin" or exc.errno != errno.EPERM:
                raise
        if not allow_settle:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.02, remaining))
    raise SmokeError("Could not confirm isolated OpenCode process group removal")


@contextmanager
def _opencode_process(command: list[str], env: dict[str, str], cwd: Path):
    """Keep credentials, skill bodies and CLI diagnostics out of reports."""
    try:
        child = subprocess.Popen(
            command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError:
        raise SmokeError("Isolated OpenCode command failed") from None
    try:
        yield child
    finally:
        try:
            child.stdout.close()
        finally:
            try:
                _stop_opencode_group(child)
            except OSError:
                raise SmokeError("Could not confirm isolated OpenCode process cleanup") from None


def _opencode_read(child: subprocess.Popen, deadline: float, *, startup: bool = False) -> str:
    """Wait for one startup line, or for the complete output of a CLI call."""
    data = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ)
        while True:
            if not selector.select(_remaining(deadline)):
                raise SmokeError("OpenCode skill discovery timed out")
            chunk = os.read(child.stdout.fileno(), 65536)
            if not chunk:
                if startup:
                    raise SmokeError("OpenCode server exited before readiness")
                break
            data.extend(chunk)
            if len(data) > (4096 if startup else 8 * 1024 * 1024):
                raise SmokeError("OpenCode output exceeded the size limit")
            if startup and b"\n" in data:
                data = data.partition(b"\n")[0].removesuffix(b"\r")
                break
    if not startup:
        while (status := _opencode_exit(child)) is None:
            time.sleep(min(0.01, _remaining(deadline)))
        if status.si_code != os.CLD_EXITED or status.si_status != 0:
            raise SmokeError("Isolated OpenCode command failed")
    _remaining(deadline)
    try:
        return data.decode("utf-8")
    except UnicodeError:
        raise SmokeError("Invalid OpenCode response") from None


def _check_opencode_skills(raw: str, plugin: Path, package: dict[str, Any]) -> list[str]:
    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Duplicate OpenCode response field")
        return fields

    try:
        response = json.loads(raw, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        raise SmokeError("Invalid OpenCode skill response") from None
    rows = response.get("data") if isinstance(response, dict) else None
    if not isinstance(rows, list) or response.get("error") is not None:
        raise SmokeError("OpenCode did not return the skill list")
    visible: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise SmokeError("Invalid OpenCode skill record")
        skill = row["id"]
        if not skill.startswith("factory-"):  # Built-in skills belong to OpenCode.
            continue
        if skill not in OPENCODE_SKILLS or skill in visible:
            raise SmokeError("Duplicate or unexpected OpenCode Factory skill")
        description, content = _opencode_skill(package["contents"], skill, package["launcher"])
        expected = plugin / "skills" / skill / "SKILL.md"
        if (
            row.get("name") != skill
            or row.get("autoinvoke", True) is not True
            or row.get("description") != description
            or row.get("content") != content
            or row.get("path") != str(expected)
            or expected.resolve(strict=True) != expected
        ):
            raise SmokeError(f"OpenCode loaded an inactive or mismatched skill: {skill}")
        visible.add(skill)
    if visible != set(OPENCODE_SKILLS):
        raise _SkillsPending("OpenCode did not register all Factory skills")
    return sorted(visible)


def _discover_opencode(
    binary: str, env: dict[str, str], cwd: Path, plugin: Path, package: dict[str, Any],
) -> tuple[list[str], int]:
    # A new standalone request restarts discovery. Keep one authenticated server
    # per registration and only trust its own readiness line, never an open port.
    password = secrets.token_hex(32)
    private = dict(env, OPENCODE_PASSWORD=password, OPENCODE_SERVER_PASSWORD=password)
    deadline = time.monotonic() + _OPENCODE_DISCOVERY_SECONDS
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = str(listener.getsockname()[1])
    url = f"http://127.0.0.1:{port}"
    serve = [binary, "serve", "--hostname", "127.0.0.1", "--port", port]
    query = [binary, "api", "--server", url, "GET", "/api/skill"]
    with _opencode_process(serve, private, cwd) as server:
        ready = _opencode_read(server, deadline, startup=True)
        if ready.removesuffix("/") != f"server listening on {url}":
            raise SmokeError("Unexpected OpenCode server address")
        attempts = 0
        while True:
            _remaining(deadline)
            if _opencode_exit(server) is not None:
                raise SmokeError("OpenCode server exited during discovery")
            attempts += 1
            with _opencode_process(query, private, cwd) as client:
                raw = _opencode_read(client, deadline)
            if _opencode_exit(server) is not None:
                raise SmokeError("OpenCode server exited during discovery")
            try:
                visible = _check_opencode_skills(raw, plugin, package)
            except _SkillsPending:
                time.sleep(min(0.25, _remaining(deadline)))
                continue
            _remaining(deadline)
            return visible, attempts


def _install_opencode(
    binary: str, archive: Path, home: Path, root: Path,
    package: dict[str, Any], previous: dict[str, Any] | None,
) -> dict[str, Any]:
    env = _minimal_env(home, "opencode")
    env.update(OPENCODE_DISABLE_AUTOUPDATE="1", OPENCODE_DISABLE_MODELS_FETCH="1")
    # OpenCode walks to the filesystem root for project settings and skills.
    # Keep both the archive contents and any calling project out of that search.
    workdir = root.resolve() / "workspace"
    workdir.mkdir()
    for parent in workdir.parents:
        for name in (".opencode", "opencode.json", "opencode.jsonc", ".agents/skills", ".claude/skills"):
            if os.path.lexists(parent / name):
                raise SmokeError("OpenCode smoke needs a temporary directory outside project configuration")
    config = Path(env["XDG_CONFIG_HOME"]) / "opencode/opencode.json"
    config.parent.mkdir()
    if not _opencode_processes_supported():
        raise SmokeError("OpenCode requires POSIX process groups and waitid with WNOWAIT (macOS Python 3.14)")
    with _opencode_process([binary, "--version"], env, workdir) as client:
        version = _opencode_read(client, time.monotonic() + 30).strip()
    if not re.fullmatch(rf"(?:opencode )?v?{re.escape(OPENCODE_VERSION)}", version, re.IGNORECASE):
        raise SmokeError(f"OpenCode {OPENCODE_VERSION} is required")

    def register(folder: Path, inspected: dict[str, Any]) -> dict[str, Any]:
        # Replace just the one skills entry in this disposable profile. Never
        # submit a ZIP to plugin add: it only accepts npm or Git packages.
        plugin = folder / "plugins/factory"
        with tempfile.NamedTemporaryFile(dir=config.parent, delete=False) as stream:
            stream.write(_canonical_json({"skills": [str(plugin / "skills")]}))
        os.replace(stream.name, config)
        visible, attempts = _discover_opencode(binary, env, workdir, plugin, inspected)
        if config.read_bytes() != _canonical_json({"skills": [str(plugin / "skills")]}):
            raise SmokeError("OpenCode registration changed during discovery")
        return {
            "version": inspected["version"],
            "source_commit": inspected["source_commit"],
            "zip_sha256": inspected["zip_sha256"],
            "loaded_path": str(plugin),
            "cli_visible_skills": visible,
            "discovery_attempts": attempts,
            "installed_file_count": verify_loaded_payload(inspected, plugin),
        }

    upgrade = {}
    if previous is not None:
        old = extract_validated(previous, root / f"previous-{previous['version']}")
        before = register(old, previous)
        upgrade = {
            "from": before,
            "same_version": previous["version"] == package["version"],
            "previous_copy_remains": old.exists(),
            "loaded_path_changed": before["loaded_path"] != str(archive / "plugins/factory"),
        }
    loaded = register(archive, package)
    plugin = Path(loaded["loaded_path"])
    if previous is not None:
        upgrade["to"] = loaded
        upgrade["rollback"] = register(old, previous)
        loaded = register(archive, package)
        verify_loaded_payload(previous, Path(upgrade["from"]["loaded_path"]))
    return {
        **loaded,
        "cli_version": version,
        "skills": sorted(_packaged_skills(package["contents"])),
        "skill_visibility_evidence": "OpenCode skill.list matched Factory IDs, paths, descriptions and bodies.",
        **_verify_installed_runner(package, plugin, env, workdir),
        **({"upgrade": upgrade} if previous is not None else {}),
    }


def _environment() -> dict[str, Any]:
    """Record where the check ran; a result says nothing about another platform."""
    git_version = None
    # The current directory may hold an untrusted git. Windows looks there first
    # and returns a relative path; PATH may also name it by its absolute path.
    # The version is optional, so skip it instead of searching further.
    executable = shutil.which("git")
    if executable is not None and os.path.isabs(executable):
        try:
            if not os.path.samefile(os.path.dirname(executable), os.curdir):
                git = subprocess.run([executable, "--version"], capture_output=True, encoding="utf-8", timeout=10, check=False)
                git_version = git.stdout.strip() or None
        except (OSError, subprocess.TimeoutExpired):
            pass
    return {
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "git": git_version,
    }


def smoke(
    zip_path: Path,
    *,
    target: str,
    expected_source_commit: str | None = None,
    static_only: bool = False,
    codex_cli: str = "codex",
    claude_cli: str = "claude",
    opencode_cli: str = "opencode",
    upgrade_from: Path | None = None,
) -> dict[str, Any]:
    package = inspect_package(
        zip_path,
        target=target,
        expected_source_commit=expected_source_commit,
    )
    report = {key: value for key, value in package.items() if key not in {"members", "contents"}}
    previous = None if upgrade_from is None else inspect_previous_package(upgrade_from, target=target)
    if previous is not None:
        if static_only:
            raise SmokeError("--upgrade-from needs an installation; do not combine it with --static-only")
        if _release_number(previous["version"]) > _release_number(package["version"]):
            raise SmokeError("--upgrade-from needs an older release than --zip")
        if previous["zip_sha256"] == package["zip_sha256"]:
            raise SmokeError("--upgrade-from needs a build other than --zip")
        if _plugin_members(previous) == _plugin_members(package):
            raise SmokeError("--upgrade-from has the same plugin files as --zip, so an update would prove nothing")
    report["environment"] = _environment()
    report["result"] = "static-validation-passed"
    if static_only:
        return report

    with tempfile.TemporaryDirectory(prefix="factory-package-smoke-") as temporary:
        root = Path(temporary).resolve()
        home = root / "home"
        home.mkdir()
        if target == "opencode":
            archive = extract_validated(package, root / f"factory-{package['version']}")
            install_result = _install_opencode(opencode_cli, archive, home, root, package, previous)
        else:
            archive = extract_validated(previous or package, root / "marketplace")
            install = _install_codex if target == "codex" else _install_claude
            binary = codex_cli if target == "codex" else claude_cli
            install_result = install(binary, archive, home, root, package, previous)
        required_skills = sorted(package["skills"])
        if install_result["skills"] != required_skills:
            raise SmokeError("Installed plugin does not contain all configured Factory skills")
        if install_result["cli_visible_skills"] != required_skills:
            raise SmokeError("Native CLI does not expose all configured Factory skills")
        if install_result["runner_identity"].get("runner_sha256") is None:
            raise SmokeError("Installed Factory runner identity was not verified")
        # Only the current release must ship both operators. Previous Codex
        # and Claude Code packages can predate their inclusion.
        plugin = Path(install_result["loaded_path"])
        verify_loaded_payload(package, archive / "plugins/factory")
        for path in OPERATOR_PATHS:
            script = archive / path
            if script.resolve(strict=True) != script or script.read_bytes() != package["contents"][path]:
                raise SmokeError("Extracted operator differs from the inspected package")
        try:
            report["operators"] = {
                "archive_root": check_operators(archive, installed=False),
                "installed": check_operators(plugin, installed=True),
            }
        except ValueError as exc:
            raise SmokeError("Factory operator smoke failed") from exc
        verify_loaded_payload(package, plugin)
        report["result"] = "isolated-upgrade-passed" if previous else "isolated-install-passed"
        report["install"] = install_result
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip", required=True, type=Path, dest="zip_path")
    parser.add_argument("--target", required=True, choices=TARGETS)
    parser.add_argument("--source-commit", help="Require this exact full source commit ID")
    parser.add_argument("--static-only", action="store_true", help="Validate without installing a local CLI plugin")
    parser.add_argument(
        "--upgrade-from", type=Path, metavar="ZIP",
        help="Install this older release, or another build of the same version, first, then update it to --zip in the same temporary profile",
    )
    parser.add_argument("--codex-cli", default="codex")
    parser.add_argument("--claude-cli", default="claude")
    parser.add_argument("--opencode-cli", default="opencode")
    args = parser.parse_args(argv)
    try:
        result = smoke(
            args.zip_path,
            target=args.target,
            expected_source_commit=args.source_commit,
            static_only=args.static_only,
            codex_cli=args.codex_cli,
            claude_cli=args.claude_cli,
            opencode_cli=args.opencode_cli,
            upgrade_from=args.upgrade_from,
        )
    except (OSError, SmokeError, PackageError) as exc:
        print(f"factory_package_smoke: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.dont_write_bytecode = True  # scoped self-host refuses __pycache__
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "factory"))
    from factory import check_python

    check_python()
    raise SystemExit(main())
