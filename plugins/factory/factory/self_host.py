"""Pinned self-host grants for narrowly scoped factory changes.

Grant files are explicit operator inputs. They are read once from a protected,
external regular file and converted to a path-free record suitable for durable
run state. The package fingerprint binds work to the currently installed
factory runner rather than to code inside the target checkout.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import sources


_OID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_ISSUE_RE = re.compile(r"(?P<owner>[A-Za-z0-9][A-Za-z0-9_.-]*)/(?P<repo>[A-Za-z0-9][A-Za-z0-9_.-]*)#(?P<number>[1-9][0-9]*)\Z")
_ISSUE_URL_RE = re.compile(
    r"https://github\.com/(?P<owner>[A-Za-z0-9][A-Za-z0-9_.-]*)/"
    r"(?P<repo>[A-Za-z0-9][A-Za-z0-9_.-]*)/issues/(?P<number>[1-9][0-9]*)\Z"
)
_MAX_GRANT_BYTES = 16_384
_MAX_GRANT_PATHS = 12
_MAX_PATH_BYTES = 1_024
_MAX_COMPONENT_BYTES = 255
_MAX_PATH_DEPTH = 64
_MAX_RUNNER_FILE_BYTES = 2 * 1024 * 1024
_MAX_RUNNER_BYTES = 16 * 1024 * 1024
_GRANT_KEYS = {
    "schema_version",
    "repo_root",
    "git_common_dir",
    "base_revision",
    "issue",
    "issue_sha256",
    "paths",
    "runner_sha256",
    "recipe_sha256",
    "image_id",
}
_RECORD_KEYS = {
    "schema_version",
    "repo_sha256",
    "grant_sha256",
    "base_revision",
    "issue",
    "issue_sha256",
    "paths",
    "runner_sha256",
    "recipe_sha256",
    "image_id",
}
_AGENT_CONTROL_NAMES = {"agent.md", "agents.md", "claude.md", "codex.md", "gemini.md"}
_PROTECTED_MODULE_PATHS = {
    f"plugins/factory/factory/{name}.py"
    for name in ("agents", "branch", "cli", "preview", "sources", "state", "workflow")
}
_DENIED_PATH_NAMES = {
    ".gitattributes",
    ".gitconfig",
    ".gitignore",
    ".gitmodules",
    ".pre-commit-config.yaml",
    "marketplace.json",
    "marketplace.yaml",
    "marketplace.yml",
    "mypy.ini",
    "package_factory.py",
    "plugin.json",
    "pyproject.toml",
    "pytest.ini",
    "ruff.toml",
    "self_host.py",
    "setup.cfg",
    "tox.ini",
}


class SelfHostError(ValueError):
    """Raised when a self-host grant or a bound run fails validation."""


def _canonical_bytes(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8", "strict")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise SelfHostError("Value cannot be represented as canonical JSON") from exc


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _reject_constant(_value: str) -> None:
    raise SelfHostError("Grant JSON contains a non-finite number")


def _object_without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise SelfHostError("Grant JSON contains a duplicate object key")
        value[key] = item
    return value


def _parse_json(raw: bytes) -> dict[str, Any]:
    try:
        text = raw.decode("utf-8", "strict")
        value = json.loads(
            text,
            object_pairs_hook=_object_without_duplicates,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SelfHostError("Grant is not valid UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise SelfHostError("Grant must be a JSON object")
    return value


def _revision(value: Any, label: str = "base_revision") -> str:
    if not isinstance(value, str) or not _OID_RE.fullmatch(value):
        raise SelfHostError(f"{label} must be a lowercase full Git object ID")
    return value


def _sha256(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise SelfHostError(f"{label} must be a lowercase SHA-256 digest")
    return value


def _canonical_issue(value: Any) -> str:
    if not isinstance(value, str):
        raise SelfHostError("issue must be a canonical owner/repo#N string")
    match = _ISSUE_RE.fullmatch(value)
    if match is None:
        raise SelfHostError("issue must be a canonical owner/repo#N string")
    number = int(match.group("number"))
    if number > 2_147_483_647 or str(number) != match.group("number"):
        raise SelfHostError("issue number must be a canonical positive 32-bit integer")
    return value


def _path_key(component: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", component).casefold())


def hard_denied_path(path: str) -> bool:
    """Apply deny rules before any explicit path grant can allow a path."""
    components = [part.casefold() for part in path.split("/")]
    if sources._is_sensitive_path(path):
        return True
    if any(
        part in {".git", ".agents", ".codex", ".omc"}
        or part in _AGENT_CONTROL_NAMES
        or part in _DENIED_PATH_NAMES
        for part in components
    ):
        return True
    if ".github" in components:
        return True
    if components[:2] == ["plugins", "factory"]:
        return path not in _PROTECTED_MODULE_PATHS
    return False


def _validate_path(path: Any) -> str:
    if not isinstance(path, str) or not sources._safe_relative_path(path):
        raise SelfHostError("Grant paths must be safe repository-relative paths")
    try:
        encoded = path.encode("utf-8", "strict")
        sizes = [len(part.encode("utf-8", "strict")) for part in path.split("/")]
    except UnicodeEncodeError as exc:
        raise SelfHostError("Grant path is not valid UTF-8") from exc
    components = path.split("/")
    if len(encoded) > _MAX_PATH_BYTES or len(components) > _MAX_PATH_DEPTH:
        raise SelfHostError("Grant path exceeds repository path limits")
    if any(size > _MAX_COMPONENT_BYTES for size in sizes):
        raise SelfHostError("Grant path component exceeds repository path limits")
    if any(sources._windows_component_violations(part) for part in components):
        raise SelfHostError("Grant path is not Windows-compatible")
    if sources._is_sensitive_path(path):
        raise SelfHostError("Grant path is sensitive or credential-like")
    if hard_denied_path(path):
        raise SelfHostError("Grant path targets a hard-denied control path")
    return path


def _paths(value: Any) -> list[str]:
    if not isinstance(value, list) or not value or len(value) > _MAX_GRANT_PATHS:
        raise SelfHostError(f"paths must contain 1 to {_MAX_GRANT_PATHS} exact paths")
    paths = [_validate_path(path) for path in value]
    if len(set(paths)) != len(paths):
        raise SelfHostError("Grant paths must be unique")
    sibling_names: dict[tuple[str, str], str] = {}
    for path in paths:
        parent = ""
        for component in path.split("/"):
            key = (parent, _path_key(component))
            previous = sibling_names.get(key)
            if previous is not None and previous != component:
                raise SelfHostError("Grant paths contain a case or Unicode-normalization collision")
            sibling_names[key] = component
            parent = f"{parent}/{_path_key(component)}"
    path_set = set(paths)
    for path in paths:
        components = path.split("/")
        for index in range(1, len(components)):
            if "/".join(components[:index]) in path_set:
                raise SelfHostError("Grant paths contain a file/directory collision")
    return sorted(paths)


def _absolute_canonical_path(value: Any, label: str) -> Path:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise SelfHostError(f"{label} must be an absolute canonical path")
    candidate = Path(value)
    if not candidate.is_absolute():
        raise SelfHostError(f"{label} must be an absolute canonical path")
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise SelfHostError(f"{label} cannot be resolved") from exc
    if str(resolved) != value or not resolved.is_dir():
        raise SelfHostError(f"{label} must name an existing canonical directory")
    return resolved


def _outside(path: Path, protected: tuple[Path, ...], label: str) -> None:
    for root in protected:
        try:
            path.relative_to(root)
        except ValueError:
            continue
        raise SelfHostError(f"{label} must be outside the target repository and Git metadata")


def _repository_identity(repo: Any) -> tuple[Path, Path, str]:
    from .sources import Repository

    if not isinstance(repo, Repository):
        raise SelfHostError("repo must be a Repository")
    try:
        root = Path(repo.root).resolve(strict=True)
        result = sources.git_run(root, "rev-parse", "--git-common-dir")
        common_text = result.stdout.decode("utf-8", "strict").strip()
        common = Path(common_text)
        if not common.is_absolute():
            common = root / common
        common = common.resolve(strict=True)
    except (OSError, RuntimeError, UnicodeDecodeError, sources.SourceError) as exc:
        raise SelfHostError("Cannot verify target repository identity") from exc
    identity = _digest({"repo_root": str(root), "git_common_dir": str(common)})
    return root, common, identity


def _runtime_root() -> Path:
    try:
        module = Path(__file__).resolve(strict=True)
        plugin_root = module.parent.parent.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise SelfHostError("Cannot resolve the active factory package") from exc
    if module.parent.name != "factory":
        raise SelfHostError("Active factory package has an unexpected layout")
    return plugin_root


def runner_sha256() -> str:
    """Fingerprint active package metadata, launcher, and Python runtime bytes."""
    root = _runtime_root()
    manifest = root / "plugin.json"
    launcher = root / "bin" / "factory"
    module_dir = root / "factory"
    try:
        modules = sorted(module_dir.glob("*.py"), key=lambda item: item.name)
    except OSError as exc:
        raise SelfHostError("Cannot enumerate active factory runtime modules") from exc
    files = [manifest, launcher, *modules]
    if not modules or any(path.is_symlink() for path in files):
        raise SelfHostError("Active factory package files must be regular, non-symlink files")
    digest = hashlib.sha256()
    total = 0
    for path in files:
        try:
            resolved = path.resolve(strict=True)
            resolved.relative_to(root)
            before = resolved.stat()
            if not stat.S_ISREG(before.st_mode) or before.st_size > _MAX_RUNNER_FILE_BYTES:
                raise SelfHostError("Active factory package contains a non-regular or oversized file")
            data = resolved.read_bytes()
            after = resolved.stat()
        except (OSError, RuntimeError, ValueError) as exc:
            if isinstance(exc, SelfHostError):
                raise
            raise SelfHostError("Cannot read active factory package files") from exc
        if (
            (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            or len(data) != before.st_size
        ):
            raise SelfHostError("Active factory package changed while fingerprinting")
        total += len(data)
        if total > _MAX_RUNNER_BYTES:
            raise SelfHostError("Active factory package exceeds fingerprint byte limits")
        relative = path.relative_to(root).as_posix().encode("utf-8", "strict")
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def _grant_payload(value: dict[str, Any]) -> dict[str, Any]:
    if set(value) != _GRANT_KEYS:
        raise SelfHostError("Grant schema is invalid")
    version = value.get("schema_version")
    if type(version) is not int or version != 1:
        raise SelfHostError("Unsupported self-host grant schema version")
    repo_root = _absolute_canonical_path(value.get("repo_root"), "repo_root")
    common_dir = _absolute_canonical_path(value.get("git_common_dir"), "git_common_dir")
    return {
        "schema_version": 1,
        "repo_root": str(repo_root),
        "git_common_dir": str(common_dir),
        "base_revision": _revision(value.get("base_revision")),
        "issue": _canonical_issue(value.get("issue")),
        "issue_sha256": _sha256(value.get("issue_sha256"), "issue_sha256"),
        "paths": _paths(value.get("paths")),
        "runner_sha256": _sha256(value.get("runner_sha256"), "runner_sha256"),
        "recipe_sha256": _sha256(value.get("recipe_sha256"), "recipe_sha256"),
        "image_id": value.get("image_id"),
    }


def validate_record(value: Any) -> dict[str, Any]:
    """Validate and return a copy of a path-free persisted grant record."""
    if not isinstance(value, dict) or set(value) != _RECORD_KEYS:
        raise SelfHostError("Persisted self-host scope schema is invalid")
    version = value.get("schema_version")
    if type(version) is not int or version != 1:
        raise SelfHostError("Unsupported persisted self-host scope version")
    record = {
        "schema_version": 1,
        "repo_sha256": _sha256(value.get("repo_sha256"), "repo_sha256"),
        "grant_sha256": _sha256(value.get("grant_sha256"), "grant_sha256"),
        "base_revision": _revision(value.get("base_revision")),
        "issue": _canonical_issue(value.get("issue")),
        "issue_sha256": _sha256(value.get("issue_sha256"), "issue_sha256"),
        "paths": _paths(value.get("paths")),
        "runner_sha256": _sha256(value.get("runner_sha256"), "runner_sha256"),
        "recipe_sha256": _sha256(value.get("recipe_sha256"), "recipe_sha256"),
        "image_id": value.get("image_id"),
    }
    if not isinstance(record["image_id"], str) or not _IMAGE_ID_RE.fullmatch(record["image_id"]):
        raise SelfHostError("image_id must be a pinned sha256 Docker image identifier")
    return record


def issue_digest(issue: dict[str, Any], base_revision: str) -> str:
    """Bind an issue's canonical repository, number, title, body, and base."""
    base = _revision(base_revision)
    try:
        from .state import _issue_record, _nonempty_text

        normalized = _issue_record(issue)
        title = _nonempty_text(normalized.get("title"), "issue.title")
        body = normalized.get("body")
        if body is not None and not isinstance(body, str):
            raise SelfHostError("issue.body must be a string or null")
        url = normalized["url"]
    except SelfHostError:
        raise
    except Exception as exc:
        raise SelfHostError("Issue content cannot be validated") from exc
    match = _ISSUE_URL_RE.fullmatch(url)
    if match is None or match.group("number") != str(normalized["number"]):
        raise SelfHostError("Issue URL is not a canonical GitHub issue URL")
    canonical = {
        "base_revision": base,
        "issue": {
            "repository": f"{match.group('owner')}/{match.group('repo')}",
            "number": normalized["number"],
            "title": title,
            "body": body,
        },
    }
    return _digest(canonical)


def issue_reference(issue: dict[str, Any]) -> str:
    """Return the exact canonical owner/repo#N identity from a Store issue."""
    try:
        from .state import _issue_record

        normalized = _issue_record(issue)
    except Exception as exc:
        raise SelfHostError("Issue identity cannot be validated") from exc
    match = _ISSUE_URL_RE.fullmatch(normalized["url"])
    if match is None or match.group("number") != str(normalized["number"]):
        raise SelfHostError("Issue URL is not a canonical GitHub issue URL")
    return f"{match.group('owner')}/{match.group('repo')}#{normalized['number']}"


def recipe_digest(recipe: dict[str, Any]) -> str:
    """Return the existing workflow digest for its normalized preview recipe."""
    try:
        from .preview import normalize_recipe

        normalized = normalize_recipe(recipe)
    except Exception as exc:
        raise SelfHostError("Recipe cannot be normalized") from exc
    return _digest(normalized)


@dataclass(frozen=True)
class Grant:
    """An immutable in-memory grant pinned to one checkout and runner."""

    _repo_root: Path
    _common_dir: Path
    _repo_sha256: str
    _grant_sha256: str
    base_revision: str
    issue: str
    issue_sha256: str
    paths: tuple[str, ...]
    runner_sha256: str
    recipe_sha256: str
    image_id: str

    def record(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "repo_sha256": self._repo_sha256,
            "grant_sha256": self._grant_sha256,
            "base_revision": self.base_revision,
            "issue": self.issue,
            "issue_sha256": self.issue_sha256,
            "paths": list(self.paths),
            "runner_sha256": self.runner_sha256,
            "recipe_sha256": self.recipe_sha256,
            "image_id": self.image_id,
        }

    def check(self, repo: Any, revision: str) -> None:
        """Recheck checkout identity, base HEAD, scope, and active runner bytes."""
        root, common, identity = _repository_identity(repo)
        if root != self._repo_root or common != self._common_dir or identity != self._repo_sha256:
            raise SelfHostError("Target repository identity differs from the granted checkout")
        if revision != self.base_revision:
            raise SelfHostError("Requested revision differs from the granted base")
        if getattr(repo, "revision", None) != self.base_revision:
            raise SelfHostError("Repository snapshot differs from the granted base")
        try:
            live = sources.git_run(root, "rev-parse", "--verify", "--end-of-options", "HEAD^{commit}")
            live_revision = live.stdout.decode("ascii", "strict").strip()
        except (sources.SourceError, UnicodeDecodeError) as exc:
            raise SelfHostError("Cannot verify live repository HEAD") from exc
        if live_revision != self.base_revision:
            raise SelfHostError("Live repository HEAD has moved from the granted base")
        runtime_root = _runtime_root()
        _outside(runtime_root, (root, common), "Active factory package")
        if runner_sha256() != self.runner_sha256:
            raise SelfHostError("Active factory runner fingerprint differs from the grant")


def _read_grant(path: Path, repo_root: Path, common_dir: Path) -> bytes:
    if not hasattr(os, "geteuid"):
        raise SelfHostError("Platform cannot verify grant-file ownership")
    caller_uid = os.geteuid()
    try:
        if not path.is_absolute():
            raise SelfHostError("Grant path must be absolute")
        canonical = path.parent.resolve(strict=True) / path.name
        if path != Path(os.path.abspath(path)) or path != canonical:
            raise SelfHostError("Grant path must be canonical")
        _outside(canonical, (repo_root, common_dir), "Grant file")
        before_path = canonical.lstat()
        if stat.S_ISLNK(before_path.st_mode) or not stat.S_ISREG(before_path.st_mode):
            raise SelfHostError("Grant must be a regular non-symlink file")
        if before_path.st_uid != caller_uid or before_path.st_mode & 0o022:
            raise SelfHostError("Grant must be caller-owned and not group/world-writable")
        if not hasattr(os, "O_NOFOLLOW"):
            raise SelfHostError("Platform does not support no-follow grant opening")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(canonical, flags)
    except SelfHostError:
        raise
    except (OSError, RuntimeError) as exc:
        raise SelfHostError("Grant file cannot be opened safely") from exc
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_uid != caller_uid or before.st_mode & 0o022:
            raise SelfHostError("Grant file must be caller-owned and protected")
        if (
            before.st_dev != before_path.st_dev
            or before.st_ino != before_path.st_ino
            or before.st_size != before_path.st_size
            or before.st_mode != before_path.st_mode
            or before.st_uid != before_path.st_uid
        ):
            raise SelfHostError("Grant file changed between path check and open")
        if before.st_size < 1 or before.st_size > _MAX_GRANT_BYTES:
            raise SelfHostError("Grant file is empty or exceeds the byte limit")
        chunks: list[bytes] = []
        remaining = _MAX_GRANT_BYTES + 1
        while remaining:
            chunk = os.read(descriptor, min(remaining, 4_096))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        after = os.fstat(descriptor)
        try:
            path_after = canonical.lstat()
        except OSError as exc:
            raise SelfHostError("Grant file path changed while reading") from exc
        identity_before = (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mode,
            before.st_uid,
            before.st_gid,
            before.st_mtime_ns,
            before.st_ctime_ns,
        )
        identity_after = (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mode,
            after.st_uid,
            after.st_gid,
            after.st_mtime_ns,
            after.st_ctime_ns,
        )
        if (
            identity_before != identity_after
            or path_after.st_dev != before.st_dev
            or path_after.st_ino != before.st_ino
            or path_after.st_size != before.st_size
            or path_after.st_mode != before.st_mode
            or path_after.st_uid != before.st_uid
        ):
            raise SelfHostError("Grant file changed while reading")
        raw = b"".join(chunks)
        if len(raw) != before.st_size or len(raw) > _MAX_GRANT_BYTES:
            raise SelfHostError("Grant file size changed or exceeds the byte limit")
        return raw
    finally:
        os.close(descriptor)


def load_grant(path: str | os.PathLike[str], repo: Any) -> Grant:
    """Read an explicitly supplied, protected grant external to the checkout."""
    root, common, repo_sha = _repository_identity(repo)
    if not isinstance(path, (str, os.PathLike)):
        raise SelfHostError("grant path must be a filesystem path")
    grant_path = Path(path)
    raw = _read_grant(grant_path, root, common)
    payload = _parse_json(raw)
    normalized = _grant_payload(payload)
    if normalized["repo_root"] != str(root) or normalized["git_common_dir"] != str(common):
        raise SelfHostError("Grant repository paths do not match this checkout")
    if normalized["base_revision"] != repo.revision:
        raise SelfHostError("Grant base revision does not match this repository snapshot")
    runtime_root = _runtime_root()
    _outside(runtime_root, (root, common), "Active factory package")
    actual_runner = runner_sha256()
    if normalized["runner_sha256"] != actual_runner:
        raise SelfHostError("Grant runner fingerprint does not match the active package")
    recordable = {
        "schema_version": 1,
        "repo_sha256": repo_sha,
        "grant_sha256": _digest(normalized),
        "base_revision": normalized["base_revision"],
        "issue": normalized["issue"],
        "issue_sha256": normalized["issue_sha256"],
        "paths": normalized["paths"],
        "runner_sha256": normalized["runner_sha256"],
        "recipe_sha256": normalized["recipe_sha256"],
        "image_id": normalized["image_id"],
    }
    validate_record(recordable)
    grant = Grant(
        _repo_root=root,
        _common_dir=common,
        _repo_sha256=repo_sha,
        _grant_sha256=recordable["grant_sha256"],
        base_revision=normalized["base_revision"],
        issue=normalized["issue"],
        issue_sha256=normalized["issue_sha256"],
        paths=tuple(normalized["paths"]),
        runner_sha256=normalized["runner_sha256"],
        recipe_sha256=normalized["recipe_sha256"],
        image_id=normalized["image_id"],
    )
    grant.check(repo, grant.base_revision)
    return grant
