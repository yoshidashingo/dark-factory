#!/usr/bin/env python3
"""Build a deterministic Factory ZIP from an explicit, clean Git commit."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import tomllib
import unicodedata
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable


ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.19.0"
MARKETPLACE_TARGETS = ("codex", "claude-code")
TARGETS = (*MARKETPLACE_TARGETS, "opencode")
SKILLS = ("start", "stage", "issue", "status", "graph", "serve", "issue-refine", "knowledge-update")
OPENCODE_VERSION = "2.7.0"
OPENCODE_SKILLS = tuple(f"factory-{skill}" for skill in SKILLS)
OPERATOR_PATHS = ("scripts/factory_doctor.py", "scripts/factory_recipe_check.py")
CODEX_MARKETPLACE = ".agents/plugins/marketplace.json"
CLAUDE_MARKETPLACE = ".claude-plugin/marketplace.json"
CODEX_PLUGIN = "plugins/factory/plugin.json"
CLAUDE_PLUGIN = "plugins/factory/.claude-plugin/plugin.json"
COMMON_STATIC_PATHS = (
    *OPERATOR_PATHS,
    "LICENSE",
    "README.md",
    "docs/acceptance.md",
    "docs/business-rules.md",
    "docs/change-risk.md",
    "docs/clarification.md",
    "docs/delivery.md",
    "docs/evidence-learning.md",
    "docs/verification.md",
    "docs/lean.md",
    "formal/lakefile.toml",
    "formal/lean-toolchain",
    "formal/runtime_order_model.py",
    "formal/self_host_policy_vectors.json",
    "tests/test_lean.py",
    "plugins/factory/LICENSE",
    "plugins/factory/launcher/factory",
)
FORMAL_TEST_SUPPORT_PATHS = (
    "formal/runtime_order_model.py",
    "formal/self_host_policy_vectors.json",
    "tests/test_lean.py",
)
REQUIRED_FORMAL_ROOTS = (
    "OrderModel",
    "OrderInvariant",
    "RecipeApproval",
    "ReviewVerdicts",
    "SelfHostPolicy",
    "StageGate",
    "BusinessRules",
    "ChangeRisk",
)
_README_DOC_LINK = re.compile(r"\]\((docs/[^)\s?#]+\.md)(?:#[^)]*)?\)")
README_JA_PATH = "README-ja.md"
_README_JA_LINK = '<a href="README-ja.md">'
_README_EN_LINK = '<a href="README.md">'
_LEAN_ROOT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_INVALID_WINDOWS_CHARS = set('<>:"/\\|?*')
_RESERVED_DEVICE_STEM = re.compile(r"(?i)^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])$")
_FULL_COMMIT = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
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
    """Raised when a source commit or output archive is invalid."""


@dataclass(frozen=True)
class GitFile:
    path: str
    mode: str
    object_id: str


@dataclass(frozen=True)
class PackageBuild:
    output: Path
    provenance: Path
    files: tuple[str, ...]
    source_commit: str
    target: str
    version: str
    zip_sha256: str


def _readme_text(readme: bytes, label: str) -> str:
    try:
        return readme.decode("utf-8", "strict")
    except UnicodeDecodeError as exc:
        raise PackageError(f"{label} is not valid UTF-8") from exc


def _readme_package_paths(readme: bytes, readme_ja: bytes | None = None) -> tuple[str, ...]:
    """Return linked guides, requiring the paired Japanese README when declared."""
    english_text = _readme_text(readme, "README")
    paths = set(_README_DOC_LINK.findall(english_text))
    declares_japanese = _README_JA_LINK in english_text
    if readme_ja is not None and not declares_japanese:
        raise PackageError("README-ja.md is included without the English README language link")
    if declares_japanese:
        if readme_ja is None:
            raise PackageError("README.md declares Japanese but README-ja.md is missing")
        japanese_text = _readme_text(readme_ja, "README-ja.md")
        if _README_EN_LINK not in japanese_text:
            raise PackageError("README-ja.md must include the English README language link")
        paths.add(README_JA_PATH)
        paths.update(_README_DOC_LINK.findall(japanese_text))
    _check_paths(sorted(paths))
    return tuple(sorted(paths))


def _formal_library_paths(lakefile: bytes) -> tuple[str, ...]:
    try:
        config = tomllib.loads(lakefile.decode("utf-8", "strict"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise PackageError("Formal lakefile is not valid UTF-8 TOML") from exc
    libraries = config.get("lean_lib")
    if not isinstance(libraries, list) or not libraries:
        raise PackageError("Formal lakefile must declare at least one Lean library")
    roots: set[str] = set()
    for library in libraries:
        declared = library.get("roots") if isinstance(library, dict) else None
        if not isinstance(declared, list) or not declared:
            raise PackageError("Every formal Lean library must declare its roots")
        for root in declared:
            if not isinstance(root, str) or not _LEAN_ROOT.fullmatch(root):
                raise PackageError("Formal lakefile contains an invalid Lean root")
            roots.add(root)
    missing_roots = sorted(set(REQUIRED_FORMAL_ROOTS) - roots)
    if missing_roots:
        raise PackageError(f"Formal lakefile omits mandatory Lean roots: {missing_roots}")
    return tuple(sorted(f"formal/{root.replace('.', '/')}.lean" for root in roots))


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
    """Reject unsafe paths, exact duplicates, and case/Unicode path collisions."""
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


def _git(repo_root: Path, *args: str, binary: bool = False) -> bytes | str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as exc:
        raise PackageError("Git is required to build a source-pinned package") from exc
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise PackageError(f"Git command failed: {detail or 'unknown error'}")
    return result.stdout if binary else result.stdout.decode("utf-8", "strict").strip()


def _resolve_commit(repo_root: Path, requested: str) -> str:
    if not _FULL_COMMIT.fullmatch(requested):
        raise PackageError("--source-commit must be a full 40- or 64-character commit ID")
    resolved = str(_git(repo_root, "rev-parse", "--verify", f"{requested}^{{commit}}"))
    head = str(_git(repo_root, "rev-parse", "--verify", "HEAD^{commit}"))
    if resolved != requested.lower():
        raise PackageError("Resolved source commit does not match the full requested commit ID")
    if resolved != head:
        raise PackageError("Source commit must equal HEAD; check it out in a clean worktree first")
    readme = _git(repo_root, "show", f"{resolved}:README.md", binary=True)
    lakefile = _git(repo_root, "show", f"{resolved}:formal/lakefile.toml", binary=True)
    assert isinstance(readme, bytes) and isinstance(lakefile, bytes)
    readme_ja: bytes | None = None
    if _README_JA_LINK.encode("ascii") in readme:
        try:
            readme_ja_value = _git(repo_root, "show", f"{resolved}:{README_JA_PATH}", binary=True)
        except PackageError as exc:
            raise PackageError("README.md declares Japanese but README-ja.md is missing from Git") from exc
        assert isinstance(readme_ja_value, bytes)
        readme_ja = readme_ja_value
    linked_docs = _readme_package_paths(readme, readme_ja)
    formal_roots = _formal_library_paths(lakefile)
    dirty = str(
        _git(
            repo_root,
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "--",
            CODEX_MARKETPLACE,
            CLAUDE_MARKETPLACE,
            "plugins/factory",
            *COMMON_STATIC_PATHS,
            *linked_docs,
            *formal_roots,
        )
    )
    if dirty:
        raise PackageError("Package inputs differ from HEAD; commit them before packaging")
    return resolved


def _git_tree(repo_root: Path, commit: str) -> dict[str, GitFile]:
    raw = _git(repo_root, "ls-tree", "-rz", "--full-tree", commit, binary=True)
    assert isinstance(raw, bytes)
    files: dict[str, GitFile] = {}
    for record in raw.split(b"\0"):
        if not record:
            continue
        try:
            header, path_bytes = record.split(b"\t", 1)
            mode, object_type, object_id = header.decode("ascii").split(" ")
            path = path_bytes.decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise PackageError("Git tree contains an invalid package path") from exc
        if object_type == "blob":
            files[path] = GitFile(path, mode, object_id)
    return files


def _package_paths(
    target: str,
    tree: dict[str, GitFile],
    *,
    repo_root: Path,
    source_commit: str,
) -> tuple[str, ...]:
    if target not in TARGETS:
        raise PackageError(f"Unsupported target: {target}")
    marketplaces = {"codex": (CODEX_MARKETPLACE,), "claude-code": (CLAUDE_MARKETPLACE,), "opencode": ()}
    python_files = [
        path
        for path in tree
        if path.startswith("plugins/factory/factory/") and path.endswith(".py")
    ]
    skill_files = [
        path
        for path in tree
        if path.startswith("plugins/factory/skills/") and path.endswith("/SKILL.md")
    ]
    expected_skills = {f"plugins/factory/skills/{skill}/SKILL.md" for skill in SKILLS}
    if set(skill_files) != expected_skills:
        missing = sorted(expected_skills - set(skill_files))
        extra = sorted(set(skill_files) - expected_skills)
        raise PackageError(f"Expected the configured skills; missing={missing}, extra={extra}")
    required_modules = {
        "plugins/factory/factory/queue_dispatch.py",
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
    }
    if not required_modules.issubset(python_files):
        raise PackageError(f"Missing required Factory modules: {sorted(required_modules - set(python_files))}")
    required_inputs = {"README.md", "formal/lakefile.toml"}
    missing_inputs = sorted(required_inputs - set(tree))
    if missing_inputs:
        raise PackageError(f"Required package files are missing from Git: {missing_inputs}")
    readme = _read_blob(repo_root, source_commit, tree["README.md"])
    lakefile = _read_blob(repo_root, source_commit, tree["formal/lakefile.toml"])
    readme_ja: bytes | None = None
    if _README_JA_LINK.encode("ascii") in readme:
        readme_ja_file = tree.get(README_JA_PATH)
        if readme_ja_file is not None:
            readme_ja = _read_blob(repo_root, source_commit, readme_ja_file)
    linked_docs = _readme_package_paths(readme, readme_ja)
    formal_roots = _formal_library_paths(lakefile)
    # The isolated launcher fingerprints plugin.json on all targets, so the
    # Codex plugin manifest is shared runtime identity metadata. Claude also
    # receives its native .claude-plugin manifest and marketplace separately.
    plugin_manifests = (CODEX_PLUGIN, CLAUDE_PLUGIN) if target == "claude-code" else (CODEX_PLUGIN,)
    paths = tuple(sorted({
        *marketplaces[target],
        *plugin_manifests,
        *COMMON_STATIC_PATHS,
        *linked_docs,
        *formal_roots,
        *python_files,
        *skill_files,
    }))
    _check_paths(paths)
    missing = sorted(set(paths) - set(tree))
    if missing:
        raise PackageError(f"Required package files are missing from Git: {missing}")
    return tuple(sorted(paths))


def _read_blob(repo_root: Path, commit: str, git_file: GitFile) -> bytes:
    if git_file.mode not in {"100644", "100755"}:
        raise PackageError(f"Unsupported Git file mode {git_file.mode} for {git_file.path}")
    try:
        data = _git(repo_root, "cat-file", "blob", f"{commit}:{git_file.path}", binary=True)
    except PackageError as exc:
        raise PackageError(f"Could not read committed package file: {git_file.path}") from exc
    assert isinstance(data, bytes)
    _check_content(git_file.path, data)
    return data


def _check_content(path: str, data: bytes) -> None:
    if _DEVELOPER_ABSOLUTE_PATH.search(data):
        raise PackageError(f"Developer-specific absolute path found in {path}")
    if any(marker in data for marker in _SECRET_MARKERS):
        raise PackageError(f"Private-key material found in {path}")
    if any(pattern.search(data) for pattern in _CREDENTIAL_PATTERNS):
        raise PackageError(f"Credential-like token found in {path}")


def installed_operator(data: bytes) -> bytes:
    """The installed copy lives under the plugin root, outside the ZIP root."""
    assignment = b'PLUGIN_ROOT = ROOT / "plugins" / "factory"'
    definition = re.compile(rb"^PLUGIN_ROOT\b[^\n]*", re.MULTILINE)
    if definition.findall(data) != [assignment]:
        raise PackageError("Unexpected operator PLUGIN_ROOT definition")
    return definition.sub(b"PLUGIN_ROOT = ROOT", data)


_SKILL_ROOT_INSTRUCTIONS = (
    "For Claude Code, use the expanded `${CLAUDE_PLUGIN_ROOT}` as the plugin root. For Codex, "
    "resolve the absolute path of this loaded `SKILL.md` and use `Path(skill_md).resolve().parents[2]`.",
    "For Claude Code resolve the plugin root from `${CLAUDE_PLUGIN_ROOT}`. For Codex\n"
    "resolve the loaded SKILL.md with `Path(skill_md).resolve().parents[2]`.",
    "For Claude Code use the expanded `${CLAUDE_PLUGIN_ROOT}`. For Codex resolve\n"
    "the loaded SKILL.md absolute path and use `Path(skill_md).resolve().parents[2]`.",
)
_OPENCODE_ROOT = (
    "In OpenCode, use the absolute base directory of this loaded skill. "
    "Resolve `../../launcher/factory` from that directory (`<plugin-root>` is two levels up). "
    "Stop if the path is unavailable or does not match the trusted Factory installation. "
    "OpenCode hosts this skill. Factory model steps still require Codex or Claude Code."
)


def _opencode_skill(skill: str, data: bytes) -> bytes:
    """Adapt only the ID and launcher instructions. Preserve the skill's gates."""
    text = data.decode("utf-8")
    header = f"---\nname: {skill}\ndescription: "
    if not text.startswith(header) or not re.match(r"\S[^\n]*\n---\n", text[len(header):]):
        raise PackageError(f"Unexpected skill frontmatter for OpenCode: {skill}")
    matches = [instruction for instruction in _SKILL_ROOT_INSTRUCTIONS if instruction in text]
    if len(matches) != 1 or text.count("${CLAUDE_PLUGIN_ROOT}") != 1:
        raise PackageError(f"Unexpected skill root instructions for OpenCode: {skill}")
    text = text.replace(f"name: {skill}\n", f"name: factory-{skill}\n", 1)
    return text.replace(matches[0], _OPENCODE_ROOT, 1).encode("utf-8")


def _json_object(contents: dict[str, bytes], path: str) -> dict[str, object]:
    try:
        value = json.loads(contents[path].decode("utf-8"))
    except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackageError(f"Manifest is not valid UTF-8 JSON: {path}") from exc
    if not isinstance(value, dict):
        raise PackageError(f"Manifest root must be a JSON object: {path}")
    return value


def _validate_manifests(contents: dict[str, bytes]) -> None:
    codex_marketplace = _json_object(contents, CODEX_MARKETPLACE)
    codex_manifest = _json_object(contents, CODEX_PLUGIN)
    claude_marketplace = _json_object(contents, CLAUDE_MARKETPLACE)
    claude_manifest = _json_object(contents, CLAUDE_PLUGIN)

    if codex_marketplace.get("name") != "factory":
        raise PackageError("Codex marketplace name must be factory")
    codex_plugins = codex_marketplace.get("plugins")
    if not isinstance(codex_plugins, list) or len(codex_plugins) != 1 or not isinstance(codex_plugins[0], dict):
        raise PackageError("Codex marketplace must expose exactly one Factory plugin")
    codex_entry = codex_plugins[0]
    codex_source = codex_entry.get("source")
    if (
        codex_entry.get("name") != "factory"
        or not isinstance(codex_source, dict)
        or codex_source.get("source") != "local"
        or codex_source.get("path") != "./plugins/factory"
    ):
        raise PackageError("Codex marketplace source must point to ./plugins/factory")
    if (
        codex_manifest.get("$schema") != "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
        or codex_manifest.get("name") != "factory"
        or codex_manifest.get("version") != VERSION
        or not isinstance(codex_manifest.get("description"), str)
        or not codex_manifest.get("description")
    ):
        raise PackageError("Codex plugin manifest identity or version is invalid")

    if claude_marketplace.get("name") != "factory":
        raise PackageError("Claude marketplace name must be factory")
    owner = claude_marketplace.get("owner")
    claude_plugins = claude_marketplace.get("plugins")
    if (
        not isinstance(owner, dict)
        or not isinstance(owner.get("name"), str)
        or not owner.get("name")
        or not isinstance(claude_plugins, list)
        or len(claude_plugins) != 1
        or not isinstance(claude_plugins[0], dict)
    ):
        raise PackageError("Claude marketplace must have an owner and exactly one Factory plugin")
    claude_entry = claude_plugins[0]
    if (
        claude_entry.get("name") != "factory"
        or claude_entry.get("source") != "./plugins/factory"
        or claude_entry.get("version") != VERSION
    ):
        raise PackageError("Claude marketplace must use the relative Factory source and current version")
    if (
        claude_manifest.get("name") != "factory"
        or claude_manifest.get("version") != VERSION
        or not isinstance(claude_manifest.get("description"), str)
        or not claude_manifest.get("description")
    ):
        raise PackageError("Claude plugin manifest identity or version is invalid")

    for skill in SKILLS:
        relative = f"plugins/factory/skills/{skill}/SKILL.md"
        try:
            text = contents[relative].decode("utf-8")
        except (KeyError, UnicodeDecodeError) as exc:
            raise PackageError(f"Skill is not valid UTF-8: {relative}") from exc
        frontmatter = text.split("---", 2)
        if len(frontmatter) != 3 or f"name: {skill}" not in frontmatter[1] or "description:" not in frontmatter[1]:
            raise PackageError(f"Skill frontmatter is incomplete: {relative}")


def _canonical_json(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def provenance_path(output: Path) -> Path:
    return output.with_suffix(output.suffix + ".provenance.json")


def _write_temp(directory: Path, prefix: str, suffix: str, data_writer) -> Path:
    try:
        fd, name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=directory)
        os.close(fd)
    except OSError as exc:
        raise PackageError("Could not create a temporary package file") from exc
    path = Path(name)
    try:
        data_writer(path)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path


def build(
    output: Path,
    *,
    source_commit: str,
    target: str = "codex",
    repo_root: Path = ROOT,
) -> PackageBuild:
    if target not in TARGETS:
        raise PackageError(f"--target must be one of: {', '.join(TARGETS)}")
    repo_root = repo_root.resolve()
    source = _resolve_commit(repo_root, source_commit)
    tree = _git_tree(repo_root, source)
    inputs = _package_paths(target, tree, repo_root=repo_root, source_commit=source)
    contents = {path: _read_blob(repo_root, source, tree[path]) for path in inputs}
    # Check both marketplaces before deriving any target-specific files.
    for required in (CODEX_MARKETPLACE, CODEX_PLUGIN, CLAUDE_MARKETPLACE, CLAUDE_PLUGIN):
        if required not in contents:
            contents[required] = _read_blob(repo_root, source, tree[required])
    _validate_manifests(contents)

    # Only these entries are shipped. Each derived file inherits its source's Git mode.
    modes = {path: tree[path].mode for path in inputs}
    tracked = {_collision_key(path) for path in tree}

    def derive(path: str, original: str, data: bytes) -> None:
        if _collision_key(path) in tracked or path in modes:
            raise PackageError(f"Generated package path collision: {path}")
        _check_content(path, data)
        contents[path] = data
        modes[path] = tree[original].mode

    for operator in OPERATOR_PATHS:
        derive(f"plugins/factory/{operator}", operator, installed_operator(contents[operator]))
    if target == "opencode":
        for skill, skill_id in zip(SKILLS, OPENCODE_SKILLS, strict=True):
            original = f"plugins/factory/skills/{skill}/SKILL.md"
            del modes[original]
            derive(f"plugins/factory/skills/{skill_id}/SKILL.md", original, _opencode_skill(skill, contents[original]))
    paths = tuple(sorted(modes))
    _check_paths(paths)

    output.parent.mkdir(parents=True, exist_ok=True)
    provenance = provenance_path(output)
    if output.is_symlink() or provenance.is_symlink():
        raise PackageError("ZIP and provenance output paths must not be symlinks")
    if output.suffix.lower() != ".zip":
        raise PackageError("Output path must end in .zip")
    source_outputs = {
        _collision_key(str((repo_root / PurePosixPath(path)).resolve(strict=False)))
        for path in contents
    }
    if _collision_key(str(output.resolve(strict=False))) in source_outputs:
        raise PackageError("Output path would overwrite a package input")
    if _collision_key(str(provenance.resolve(strict=False))) in source_outputs:
        raise PackageError("Provenance path would overwrite a package input")
    if _collision_key(str(output.resolve(strict=False))) == _collision_key(str(provenance.resolve(strict=False))):
        raise PackageError("ZIP and provenance outputs collide")

    def write_zip(path: Path) -> None:
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED, strict_timestamps=True) as archive:
            for relative in paths:
                info = zipfile.ZipInfo(relative, date_time=(1980, 1, 1, 0, 0, 0))
                info.create_system = 3
                info.compress_type = zipfile.ZIP_STORED
                mode = int(modes[relative], 8)
                info.external_attr = (mode & 0xFFFF) << 16
                archive.writestr(info, contents[relative])

    temp_zip = _write_temp(output.parent, ".factory-package-", ".zip", write_zip)
    temp_provenance: Path | None = None
    try:
        zip_bytes = temp_zip.read_bytes()
        zip_hash = _sha256(zip_bytes)
        members = [
            {
                "path": path,
                "mode": modes[path],
                "size": len(contents[path]),
                "sha256": _sha256(contents[path]),
            }
            for path in paths
        ]
        metadata = {
            "schema_version": 1,
            "target": target,
            "version": VERSION,
            "source_commit": source,
            "zip_sha256": zip_hash,
            "members": members,
        }
        encoded = _canonical_json(metadata)
        temp_provenance = _write_temp(
            output.parent,
            ".factory-provenance-",
            ".json",
            lambda path: path.write_bytes(encoded),
        )
        os.replace(temp_zip, output)
        os.replace(temp_provenance, provenance)
        os.chmod(output, 0o644)
        os.chmod(provenance, 0o644)
    except OSError as exc:
        temp_zip.unlink(missing_ok=True)
        if temp_provenance is not None:
            temp_provenance.unlink(missing_ok=True)
        raise PackageError("Could not write ZIP and detached provenance") from exc
    return PackageBuild(output, provenance, paths, source, target, VERSION, zip_hash)


def _default_output(target: str) -> Path:
    if target not in TARGETS:
        raise PackageError(f"Unsupported target: {target}")
    return ROOT / "dist" / f"factory-{VERSION}-{target}.zip"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=TARGETS, default="codex")
    parser.add_argument("--source-commit", required=True, help="Full commit ID equal to the clean worktree HEAD")
    parser.add_argument("--output", help="ZIP output path; a detached .provenance.json file is written beside it")
    args = parser.parse_args(argv)
    output = Path(args.output) if args.output else _default_output(args.target)
    if not output.is_absolute():
        output = Path.cwd() / output
    try:
        result = build(output, target=args.target, source_commit=args.source_commit)
    except (OSError, PackageError) as exc:
        print(f"package_factory: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote {result.output}")
    print(f"Wrote detached provenance {result.provenance}")
    print(f"Target {result.target} version {result.version} source {result.source_commit}")
    print(f"ZIP SHA-256 {result.zip_sha256}; included {len(result.files)} files")
    return 0


if __name__ == "__main__":
    sys.dont_write_bytecode = True  # scoped self-host refuses __pycache__
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "factory"))
    from factory import check_python

    check_python()
    raise SystemExit(main())
