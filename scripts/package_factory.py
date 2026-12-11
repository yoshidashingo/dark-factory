#!/usr/bin/env python3
"""Build a deterministic, repo-scoped Codex factory plugin ZIP."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import tempfile
import unicodedata
import zipfile
from pathlib import Path, PurePosixPath
from typing import Iterable


ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.10.0"
DEFAULT_OUTPUT = ROOT / "dist" / f"factory-{VERSION}.zip"
SKILLS = ("start", "stage", "issue", "status", "graph", "serve")
PY_MODULES = (
    "__init__.py",
    "__main__.py",
    "agents.py",
    "branch.py",
    "cli.py",
    "preview.py",
    "sources.py",
    "self_host.py",
    "state.py",
    "workflow.py",
)
PACKAGE_PATHS = (
    ".agents/plugins/marketplace.json",
    "README.md",
    "docs/acceptance.md",
    "docs/verification.md",
    "docs/lean.md",
    "formal/OrderInvariant.lean",
    "formal/OrderModel.lean",
    "formal/lean-toolchain",
    "formal/runtime_order_model.py",
    "tests/test_lean.py",
    "plugins/factory/plugin.json",
    "plugins/factory/bin/factory",
    *(f"plugins/factory/factory/{name}" for name in PY_MODULES),
    *(f"plugins/factory/skills/{skill}/SKILL.md" for skill in SKILLS),
)
_INVALID_WINDOWS_CHARS = set('<>:"/\\|?*')
_RESERVED_DEVICE_STEM = re.compile(r"(?i)^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])$")
_DEVELOPER_ABSOLUTE_PATH = re.compile(
    rb"(?:/Users/[A-Za-z0-9._-]+(?:/|$)|/home/[A-Za-z0-9._-]+(?:/|$)|"
    rb"[A-Za-z]:\\Users\\[^\\\s]+(?:\\|$))"
)
_CREDENTIAL_PATTERNS = (
    re.compile(rb"\bgithub_pat_[A-Za-z0-9_]{30,}\b"),
    re.compile(rb"\bgh[poausr]_[A-Za-z0-9]{30,}\b"),
    re.compile(rb"\bxox[baprs]-[A-Za-z0-9-]{20,}\b"),
    re.compile(rb"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(rb"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(rb"\bsk-(?:proj-)?[A-Za-z0-9_-]{30,}\b"),
)
_SECRET_MARKERS = (
    b"-----BEGIN " b"PRIVATE KEY-----",
    b"-----BEGIN RSA " b"PRIVATE KEY-----",
    b"-----BEGIN OPENSSH " b"PRIVATE KEY-----",
)


class PackageError(ValueError):
    """Raised when the source tree cannot be packaged safely."""


def _windows_path_error(path: str) -> str | None:
    parts = path.split("/")
    if not parts or any(part in {"", ".", ".."} for part in parts):
        return "empty or traversal path component"
    for part in parts:
        if any(ord(char) < 32 for char in part):
            return f"control character in {part!r}"
        if any(char in _INVALID_WINDOWS_CHARS for char in part):
            return f"Windows-invalid character in {part!r}"
        if part.endswith((" ", ".")):
            return f"trailing space or period in {part!r}"
        device_stem = part.split(".", 1)[0].rstrip(" .")
        if _RESERVED_DEVICE_STEM.fullmatch(device_stem):
            return f"reserved Windows name {part!r}"
    return None


def _collision_key(path: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())


def _check_paths(paths: Iterable[str]) -> None:
    seen_nodes: dict[str, str] = {}
    terminal_nodes: dict[str, str] = {}
    for path in paths:
        problem = _windows_path_error(path)
        if problem:
            raise PackageError(f"Unsafe package path {path!r}: {problem}")
        parts = path.split("/")
        prefix: list[str] = []
        for index, part in enumerate(parts):
            normalized_prefix = _collision_key("/".join(prefix))
            node_key = f"{normalized_prefix}/{_collision_key(part)}"
            original = seen_nodes.get(node_key)
            if original is not None and original != part:
                raise PackageError(
                    f"Package path collision: {original!r} and {part!r} in {path!r}"
                )
            seen_nodes[node_key] = part
            if normalized_prefix in terminal_nodes:
                raise PackageError(
                    f"Package path collision: file {terminal_nodes[normalized_prefix]!r} "
                    f"is also a directory prefix of {path!r}"
                )
            prefix.append(part)
            if index == len(parts) - 1:
                terminal_key = _collision_key(path)
                prior_terminal = terminal_nodes.get(terminal_key)
                if prior_terminal is not None:
                    raise PackageError(f"Package path collision: {prior_terminal!r} and {path!r}")
                terminal_nodes[terminal_key] = path
    for terminal_key, terminal_path in terminal_nodes.items():
        parts = terminal_key.split("/")
        for end in range(1, len(parts)):
            parent_key = "/".join(parts[:end])
            if parent_key in terminal_nodes:
                raise PackageError(
                    f"Package path collision: file {terminal_nodes[parent_key]!r} "
                    f"is also a directory prefix of {terminal_path!r}"
                )


def _source_file(relative: str) -> tuple[Path, bytes]:
    path = ROOT / PurePosixPath(relative)
    current = ROOT
    for component in PurePosixPath(relative).parts:
        current = current / component
        try:
            mode = current.lstat().st_mode
        except OSError as exc:
            raise PackageError(f"Required package file is missing: {relative}") from exc
        if stat.S_ISLNK(mode):
            raise PackageError(f"Symlinks are not allowed in package paths: {relative}")
    try:
        mode = path.lstat().st_mode
        if not stat.S_ISREG(mode):
            raise PackageError(f"Package path is not a regular file: {relative}")
        data = path.read_bytes()
    except OSError as exc:
        raise PackageError(f"Could not read package file: {relative}") from exc
    if _DEVELOPER_ABSOLUTE_PATH.search(data):
        raise PackageError(f"Developer-specific absolute path found in {relative}")
    if any(marker in data for marker in _SECRET_MARKERS):
        raise PackageError(f"Private-key material found in {relative}")
    if any(pattern.search(data) for pattern in _CREDENTIAL_PATTERNS):
        raise PackageError(f"Credential-like token found in {relative}")
    return path, data


def _validate_manifests(contents: dict[str, bytes]) -> None:
    try:
        marketplace = json.loads(contents[".agents/plugins/marketplace.json"].decode("utf-8"))
        manifest = json.loads(contents["plugins/factory/plugin.json"].decode("utf-8"))
    except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackageError("Marketplace or plugin manifest is not valid UTF-8 JSON") from exc

    if marketplace.get("name") != "dark-factory":
        raise PackageError("Marketplace name must be dark-factory")
    plugins = marketplace.get("plugins")
    if not isinstance(plugins, list) or len(plugins) != 1 or not isinstance(plugins[0], dict):
        raise PackageError("Marketplace must expose exactly one factory plugin")
    entry = plugins[0]
    source = entry.get("source")
    if (
        entry.get("name") != "factory"
        or not isinstance(source, dict)
        or source.get("source") != "local"
        or source.get("path") != "./plugins/factory"
    ):
        raise PackageError("Marketplace source must point to ./plugins/factory")
    if (
        manifest.get("$schema") != "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
        or manifest.get("name") != "factory"
        or manifest.get("version") != VERSION
        or not isinstance(manifest.get("description"), str)
    ):
        raise PackageError("Plugin manifest identity or version is invalid")

    for skill in SKILLS:
        relative = f"plugins/factory/skills/{skill}/SKILL.md"
        try:
            text = contents[relative].decode("utf-8")
        except (KeyError, UnicodeDecodeError) as exc:
            raise PackageError(f"Skill is not valid UTF-8: {relative}") from exc
        frontmatter = text.split("---", 2)
        if len(frontmatter) != 3 or f"name: {skill}" not in frontmatter[1] or "description:" not in frontmatter[1]:
            raise PackageError(f"Skill frontmatter is incomplete: {relative}")


def _output_path(raw: str | None) -> Path:
    candidate = Path(raw) if raw is not None else DEFAULT_OUTPUT
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    # Resolve the parent but preserve the final component so an existing final
    # symlink can be rejected instead of following it.
    parent = candidate.parent.resolve(strict=False)
    output = parent / candidate.name
    if output.suffix.lower() != ".zip":
        raise PackageError("Output path must end in .zip")
    if _collision_key(str(output)) in {
        _collision_key(str((ROOT / PurePosixPath(path)).resolve(strict=False)))
        for path in PACKAGE_PATHS
    }:
        raise PackageError("Output path would overwrite a package input")
    try:
        if output.is_symlink():
            raise PackageError("Output path must not be a symlink")
    except OSError as exc:
        raise PackageError("Output path cannot be inspected") from exc
    return output


def build(output: Path) -> tuple[str, ...]:
    _check_paths(PACKAGE_PATHS)
    contents: dict[str, bytes] = {}
    for relative in PACKAGE_PATHS:
        _, data = _source_file(relative)
        contents[relative] = data
    _validate_manifests(contents)

    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd, temp_name = tempfile.mkstemp(prefix=".factory-package-", suffix=".zip", dir=output.parent)
        os.close(fd)
    except OSError as exc:
        raise PackageError("Could not create temporary archive") from exc
    temp_path = Path(temp_name)
    try:
        with zipfile.ZipFile(temp_path, "w", compression=zipfile.ZIP_STORED, strict_timestamps=True) as archive:
            for relative in PACKAGE_PATHS:
                info = zipfile.ZipInfo(relative, date_time=(1980, 1, 1, 0, 0, 0))
                info.create_system = 3
                info.compress_type = zipfile.ZIP_STORED
                mode = 0o100755 if relative == "plugins/factory/bin/factory" else 0o100644
                info.external_attr = (mode & 0xFFFF) << 16
                archive.writestr(info, contents[relative])
        os.replace(temp_path, output)
        os.chmod(output, 0o644)
    except OSError as exc:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise PackageError("Could not write package archive") from exc
    return PACKAGE_PATHS


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        help=f"ZIP output path (default: dist/factory-{VERSION}.zip under the repository root; relative custom paths use the current directory)",
    )
    args = parser.parse_args(argv)
    try:
        output = _output_path(args.output)
        files = build(output)
    except (OSError, PackageError) as exc:
        print(f"package_factory: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote {output}")
    print(f"Included {len(files)} files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
