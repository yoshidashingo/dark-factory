"""Create and export bounded review branches without touching a checkout index."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

from . import sources
from . import self_host as self_host_policy
from .sources import Repository


MAX_EDIT_FILES = 2_000
MAX_EDIT_BLOB_BYTES = 1_048_576
MAX_EDIT_TOTAL_BYTES = 16_777_216
MAX_SNAPSHOT_FILES = 2_000
MAX_SNAPSHOT_TOTAL_BYTES = 16_777_216
MAX_PATH_BYTES = 1_024
MAX_COMPONENT_BYTES = 255
MAX_PATH_DEPTH = 64
_OID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_RUN_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
_BRANCH_RE = re.compile(r"factory/[0-9a-f]{32}\Z")
_SELF_HOST_MODULE_PATHS = set(self_host_policy._EXECUTION_MODULE_PATHS)


class BranchError(ValueError):
    """Raised when an edit or snapshot cannot be represented safely."""

    def __init__(self, message: str, *, reason_code: str = "branch_error"):
        super().__init__(message)
        self.reason_code = reason_code


class EditValidationError(BranchError):
    """Raised when proposed edit data violates an explicit edit policy."""

    def __init__(self, message: str, *, reason_code: str = "unsafe_edit", check: str = "edit_validation"):
        super().__init__(message)
        self.reason_code = reason_code
        self.check = check


class SnapshotCapacityError(BranchError):
    """The pinned Git tree cannot fit the snapshot export limits."""

    factory_failure_class = "snapshot_capacity_exceeded"

    def __init__(self, capacity: dict[str, int]):
        self.snapshot_capacity = capacity
        self.preflight = False
        if capacity["total_bytes"] > capacity["limit_bytes"]:
            message = "Snapshot exceeds the total byte limit"
        else:
            message = "Snapshot exceeds the file-count limit"
        super().__init__(
            f"{message}: {capacity['total_bytes']} / {capacity['limit_bytes']} bytes, "
            f"{capacity['total_files']} / {capacity['limit_files']} files",
            reason_code=self.factory_failure_class,
        )


def _git(
    repo: Repository,
    *args: str,
    index_file: Path | None = None,
    input_bytes: bytes | None = None,
    env_overrides: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    """Run a built-in Git command with ambient Git configuration disabled."""

    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    environment["GIT_CONFIG_GLOBAL"] = os.devnull
    environment["GIT_NO_LAZY_FETCH"] = "1"
    if index_file is not None:
        environment["GIT_INDEX_FILE"] = str(index_file)
    if env_overrides:
        environment.update(env_overrides)
    command = [
        "git",
        "--no-replace-objects",
        "-c",
        "commit.gpgsign=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-C",
        str(repo.root),
        *args,
    ]
    try:
        result = subprocess.run(
            command,
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            timeout=sources.DEFAULT_COMMAND_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BranchError("Git command could not be completed") from exc
    if check and result.returncode != 0:
        name = args[0] if args else "command"
        raise BranchError(f"Git {name} failed")
    return result


def _decode_oid(result: subprocess.CompletedProcess[bytes], label: str) -> str:
    try:
        value = result.stdout.decode("ascii", "strict").strip()
    except UnicodeDecodeError as exc:
        raise BranchError(f"Git returned an invalid {label}") from exc
    if not _OID_RE.fullmatch(value):
        raise BranchError(f"Git returned an invalid {label}")
    return value


def _resolve_revision(repo: Repository, revision: str) -> str:
    if not isinstance(repo, Repository):
        raise BranchError("repo must be a Repository")
    if not isinstance(revision, str) or not _OID_RE.fullmatch(revision):
        raise BranchError("revision must be a full lowercase Git object ID")
    result = _git(
        repo,
        "rev-parse",
        "--verify",
        "--end-of-options",
        f"{revision}^{{commit}}",
    )
    commit = _decode_oid(result, "commit identifier")
    if commit != revision:
        raise BranchError("revision does not identify a commit")
    return commit


def _path_violations(path: str) -> list[str]:
    if not sources._safe_relative_path(path):
        return ["invalid_relative_path"]
    components = path.split("/")
    try:
        encoded = path.encode("utf-8", "strict")
        component_sizes = [len(part.encode("utf-8", "strict")) for part in components]
    except UnicodeEncodeError:
        return ["invalid_unicode_path"]
    reasons: list[str] = []
    if len(encoded) > MAX_PATH_BYTES:
        reasons.append("path_too_long")
    if len(components) > MAX_PATH_DEPTH:
        reasons.append("path_too_deep")
    if any(size > MAX_COMPONENT_BYTES for size in component_sizes):
        reasons.append("component_too_long")
    for component in components:
        reasons.extend(sources._windows_component_violations(component))
    return reasons


def _is_control_path(path: str) -> bool:
    if sources.edit_control_path_reason(path) is not None:
        return True
    components = [unicodedata.normalize("NFC", part).casefold() for part in path.split("/")]
    # This plugin is the code that enforces the edit boundary for its agents.
    return len(components) >= 2 and components[:2] == ["plugins", "factory"]


def _tree_entries(repo: Repository, revision: str) -> dict[str, tuple[str, str, str, int | None]]:
    result = _git(repo, "ls-tree", "-r", "-l", "-z", "--full-tree", revision)
    entries: dict[str, tuple[str, str, str, int | None]] = {}
    for record in result.stdout.split(b"\0"):
        if not record:
            continue
        metadata, separator, raw_path = record.partition(b"\t")
        if not separator:
            raise BranchError("Git returned an invalid tree entry")
        try:
            mode, kind, object_id, size_text = metadata.decode("ascii", "strict").split()
            path = raw_path.decode("utf-8", "strict")
        except (UnicodeDecodeError, ValueError) as exc:
            raise BranchError("The source tree contains an invalid path entry") from exc
        if size_text == "-":
            size = None
        elif size_text.isdecimal():
            size = int(size_text)
        else:
            raise BranchError("Git returned an invalid tree blob size")
        if (kind == "blob" and size is None) or not _OID_RE.fullmatch(object_id) or path in entries:
            raise BranchError("Git returned an invalid tree entry")
        entries[path] = (mode, kind, object_id, size)
        if len(entries) > MAX_SNAPSHOT_FILES:
            raise BranchError("Source tree exceeds the file-count limit")
    return entries


def _check_snapshot_capacity(
    repo: Repository, treeish: str, *, file_count_only: bool = False
) -> dict[str, int]:
    """Count Git-reported blob sizes without reading blobs or retaining entries."""
    if not isinstance(repo, Repository) or not isinstance(treeish, str) or not _OID_RE.fullmatch(treeish):
        raise BranchError("Snapshot capacity requires a pinned Git object")
    output = _git(repo, "ls-tree", "-r", "-l", "-z", "--full-tree", treeish).stdout
    total_bytes = total_files = offset = 0
    while offset < len(output):
        end = output.find(b"\0", offset)
        if end < 0:
            raise BranchError("Git returned an invalid tree entry")
        record = output[offset:end]
        offset = end + 1
        metadata, separator, path = record.partition(b"\t")
        try:
            mode, kind, object_id, size_text = metadata.decode("ascii", "strict").split()
            path.decode("utf-8", "strict")
        except (UnicodeDecodeError, ValueError) as exc:
            raise BranchError("Git returned an invalid tree entry") from exc
        if (
            not separator or not path or not _OID_RE.fullmatch(object_id)
            or mode not in {"100644", "100755"} or kind != "blob"
            or not size_text.isascii() or not size_text.isdecimal()
        ):
            raise BranchError("Snapshot contains an unverifiable or non-regular file")
        total_bytes += int(size_text)
        total_files += 1
    capacity = {
        "total_bytes": total_bytes,
        "limit_bytes": MAX_SNAPSHOT_TOTAL_BYTES,
        "total_files": total_files,
        "limit_files": MAX_SNAPSHOT_FILES,
    }
    if total_files > MAX_SNAPSHOT_FILES or (
        not file_count_only and total_bytes > MAX_SNAPSHOT_TOTAL_BYTES
    ):
        raise SnapshotCapacityError(capacity)
    return capacity


def check_snapshot_capacity(repo: Repository, revision: str) -> dict[str, int]:
    """Check the exact pinned commit before a model call or snapshot export."""
    commit = _resolve_revision(repo, revision)
    if commit != revision:
        raise BranchError("Snapshot capacity revision did not resolve to the pinned commit")
    return _check_snapshot_capacity(repo, commit)


def check_snapshot_file_count(repo: Repository, revision: str) -> None:
    """Check the base tree's enumeration bound before validating preview edits."""
    commit = _resolve_revision(repo, revision)
    _check_snapshot_capacity(repo, commit, file_count_only=True)


def _collision_key(name: str) -> str:
    return sources._windows_collision_key(name)


def _validate_tree_paths(entries: dict[str, tuple[str, str, str, int | None]]) -> None:
    siblings: dict[tuple[str, str], str] = {}
    ordered_paths = sorted(entries)
    for path in ordered_paths:
        reasons = _path_violations(path)
        if reasons:
            raise BranchError(f"Source tree has an unsafe path: {path!r} ({reasons[0]})")
        normalized_parent = ""
        for component in path.split("/"):
            key = (normalized_parent, _collision_key(component))
            previous = siblings.get(key)
            if previous is not None and previous != component:
                raise BranchError(
                    "Source tree has a case or Unicode-normalization path collision"
                )
            siblings[key] = component
            normalized_parent = f"{normalized_parent}/{_collision_key(component)}"

    paths = set(entries)
    for path in paths:
        parts = path.split("/")
        for index in range(1, len(parts)):
            ancestor = "/".join(parts[:index])
            if ancestor in paths:
                raise BranchError("Source tree has a file/directory path collision")


def _normalized_edits(
    repo: Repository,
    revision: str,
    edits: list[dict[str, Any]],
    *,
    self_host: self_host_policy.Grant | None = None,
) -> tuple[list[dict[str, Any]], dict[str, tuple[str, str, str, int | None]]]:
    commit = _resolve_revision(repo, revision)
    if not isinstance(edits, list):
        raise BranchError("edits must be a list")
    if len(edits) > MAX_EDIT_FILES:
        raise BranchError("Edit list exceeds the file-count limit")
    base = _tree_entries(repo, commit)
    _validate_tree_paths(base)
    normalized: list[dict[str, Any]] = []
    touched: set[str] = set()
    total_bytes = 0
    for edit in edits:
        if not isinstance(edit, dict) or set(edit) != {"path", "content"}:
            raise EditValidationError("Each edit must contain only path and content")
        path = edit["path"]
        content = edit["content"]
        if not isinstance(path, str):
            raise EditValidationError("Edit path must be a string")
        reasons = _path_violations(path)
        if reasons:
            raise EditValidationError(f"Unsafe edit path {path!r}: {reasons[0]}", check="path_policy")
        if sources._is_sensitive_path(path):
            raise EditValidationError(
                "Edit path is classified as sensitive", reason_code="sensitive_path"
            )
        control_reason = sources.edit_control_path_reason(path)
        scoped_module_exception = self_host is not None and path in _SELF_HOST_MODULE_PATHS
        if control_reason is not None and not scoped_module_exception:
            raise EditValidationError(
                f"Edit path is reserved for agent or workflow control: {path!r}",
                reason_code="control_path",
            )
        if _is_control_path(path) and not (
            scoped_module_exception
        ):
            raise EditValidationError(
                f"Edit path is reserved for agent or workflow control: {path!r}",
                reason_code="control_path",
            )
        if path in touched:
            raise EditValidationError(f"Duplicate edit path: {path!r}")
        touched.add(path)
        existing = base.get(path)
        if existing is not None and (
            existing[0] not in {"100644", "100755"} or existing[1] != "blob"
        ):
            raise EditValidationError(f"Edit target is not a regular file: {path!r}")
        components = path.split("/")
        for index in range(1, len(components)):
            ancestor_path = "/".join(components[:index])
            ancestor_entry = base.get(ancestor_path)
            if ancestor_entry is not None:
                raise EditValidationError(f"Edit path traverses an existing file: {ancestor_path!r}")
        if content is None:
            if existing is None:
                raise EditValidationError(f"Cannot delete a file absent from the pinned revision: {path!r}")
            normalized.append({"path": path, "content": None, "mode": existing[0]})
            continue
        if not isinstance(content, str):
            raise EditValidationError("Edit content must be UTF-8 text or null for deletion")
        try:
            content_bytes = content.encode("utf-8", "strict")
        except UnicodeEncodeError as exc:
            raise EditValidationError("Edit content is not valid UTF-8 text") from exc
        if sources._contains_obvious_secret(content, path):
            raise EditValidationError(
                f"Edit content contains material matching a secret pattern: {path!r}",
                reason_code="sensitive_path",
            )
        if len(content_bytes) > MAX_EDIT_BLOB_BYTES:
            raise EditValidationError(f"Edit exceeds the per-file byte limit: {path!r}")
        total_bytes += len(content_bytes)
        if total_bytes > MAX_EDIT_TOTAL_BYTES:
            raise EditValidationError("Edits exceed the total byte limit")
        normalized.append(
            {"path": path, "content": content, "mode": existing[0] if existing else "100644"}
        )

    final_paths = set(base)
    for edit in normalized:
        if edit["content"] is None:
            final_paths.remove(edit["path"])
        else:
            final_paths.add(edit["path"])
    final = {path: base[path] for path in base if path in final_paths}
    for edit in normalized:
        if edit["content"] is not None:
            final[edit["path"]] = (edit["mode"], "blob", "0" * len(commit), 0)
    try:
        # The pinned source tree was validated above. A failure here can only be
        # introduced by the proposed final path set, such as a case collision.
        _validate_tree_paths(final)
    except BranchError as exc:
        raise EditValidationError("Proposed edits create an invalid final path set", check="path_policy") from exc
    return normalized, base


def validate_edits(
    repo: Repository,
    revision: str,
    edits: list[dict[str, Any]],
    *,
    self_host: self_host_policy.Grant | None = None,
) -> list[dict[str, Any]]:
    """Validate path/content edits against an immutable committed tree.

    The returned entries contain ``path``, ``content``, and the preserved or
    defaulted Git file ``mode``. No worktree file or index is read or changed.
    """

    normalized, base = _normalized_edits(repo, revision, edits, self_host=self_host)
    if self_host is not None:
        _validate_scoped_edits(repo, revision, edits, normalized, base, self_host)
    return normalized


def _scoped_hard_denied(path: str) -> bool:
    if self_host_policy.hard_denied_path(path):
        return True
    if path in _SELF_HOST_MODULE_PATHS:
        return False
    # Preserve all established control-path checks outside the protected plugin.
    return _is_control_path(path)


def _validate_scoped_edits(
    repo: Repository,
    revision: str,
    edits: list[dict[str, Any]],
    normalized: list[dict[str, Any]],
    base: dict[str, tuple[str, str, str, int | None]],
    grant: self_host_policy.Grant,
) -> None:
    if not isinstance(grant, self_host_policy.Grant):
        raise BranchError("self_host must be a loaded Grant")
    try:
        grant.check(repo, revision)
    except self_host_policy.SelfHostError as exc:
        raise BranchError(str(exc)) from exc
    allowed = set(grant.paths)
    touched = {item["path"] for item in normalized}
    if not touched:
        raise EditValidationError("A scoped self-host change must contain an effective edit")
    for path in touched:
        if _scoped_hard_denied(path):
            raise EditValidationError(f"Scoped edit targets a hard-denied control path: {path!r}", check="path_policy")
    if not touched.issubset(allowed):
        raise EditValidationError("Scoped edits exceed the exact paths in the self-host grant", check="path_policy")
    raw_by_path = {item["path"]: item for item in edits}
    effective = 0
    for item in normalized:
        path = item["path"]
        if path in _SELF_HOST_MODULE_PATHS:
            existing = base.get(path)
            if existing is None or existing[0] not in {"100644", "100755"} or existing[1] != "blob":
                raise EditValidationError("Self-host code changes must replace an existing regular Python module")
            if item["content"] is None:
                raise EditValidationError("Scoped self-host changes cannot delete protected plugin code")
        if item["content"] is None:
            raise EditValidationError("Scoped self-host changes cannot delete files")
        content = item["content"]
        if sources._contains_obvious_secret(content, path):
            raise EditValidationError(f"Scoped edit contains content matching a secret pattern: {path!r}")
        current = base.get(path)
        if current is not None and current[0] == item["mode"]:
            current_bytes = _git(repo, "cat-file", "blob", current[2]).stdout
            if current_bytes == content.encode("utf-8", "strict"):
                raise EditValidationError(f"Scoped edit is a no-op: {path!r}", check="no_effective_edit")
        effective += 1
        # Confirm this exact path was present in the caller's normalized input.
        if path not in raw_by_path:
            raise BranchError("Scoped edit normalization lost a requested path")
    if effective == 0:
        raise BranchError("Scoped self-host edit set contains no effective changes")


def scoped_delta_records(normalized_edits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the canonical path/mode/byte digest records for scoped edits."""
    if not isinstance(normalized_edits, list) or not normalized_edits:
        raise BranchError("Scoped edits must be a nonempty normalized list")
    records = []
    seen: set[str] = set()
    for item in normalized_edits:
        if not isinstance(item, dict) or set(item) != {"path", "content", "mode"}:
            raise BranchError("Scoped edit is not normalized")
        path = item["path"]
        content = item["content"]
        mode = item["mode"]
        if not isinstance(path, str) or path in seen or not isinstance(content, str):
            raise BranchError("Scoped delta records require unique paths and text content")
        if mode not in {"100644", "100755"}:
            raise BranchError("Scoped delta records require regular file modes")
        seen.add(path)
        raw = content.encode("utf-8", "strict")
        records.append(
            {
                "path": path,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "size": len(raw),
                "mode": mode,
            }
        )
    return sorted(records, key=lambda item: item["path"])


def scoped_delta_digest(normalized_edits: list[dict[str, Any]]) -> str:
    """Hash the canonical sorted path/byte/mode records for operator review."""
    records = scoped_delta_records(normalized_edits)
    encoded = json.dumps(
        records,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8", "strict")
    return hashlib.sha256(encoded).hexdigest()


def _branch_ref(repo: Repository, branch: str) -> str:
    if not isinstance(branch, str) or not _BRANCH_RE.fullmatch(branch):
        raise BranchError("branch result has an invalid review branch name")
    target_key = unicodedata.normalize("NFC", branch.casefold())
    refs = _git(repo, "for-each-ref", "--format=%(refname)", "refs/heads/")
    try:
        names = refs.stdout.decode("utf-8", "strict").splitlines()
    except UnicodeDecodeError as exc:
        raise BranchError("Git returned an invalid branch name") from exc
    target_ref = f"refs/heads/{branch}"
    target_full_key = unicodedata.normalize("NFC", target_ref.casefold())
    target_parts = target_full_key.split("/")
    for existing in names:
        normalized = unicodedata.normalize("NFC", existing.casefold())
        parts = normalized.split("/")
        if normalized == target_full_key or parts == target_parts[: len(parts)] or target_parts == parts[: len(target_parts)]:
            if existing != target_ref:
                raise BranchError("A case-insensitive or namespace-colliding branch already exists")
    # On a case-insensitive filesystem Git may report a differently cased
    # loose ref using the requested spelling. Inspect directory entries too,
    # which preserve the on-disk spelling on supported filesystems.
    ref_dir = repo.common_dir / "refs" / "heads"
    try:
        expected_parts = branch.split("/")
        current = ref_dir
        for expected in expected_parts:
            if not current.is_dir():
                break
            matches = [
                entry.name for entry in current.iterdir()
                if unicodedata.normalize("NFC", entry.name.casefold())
                == unicodedata.normalize("NFC", expected.casefold())
            ]
            if any(name != expected for name in matches):
                raise BranchError("A case-insensitive or namespace-colliding branch already exists")
            exact = current / expected
            if not exact.is_dir():
                break
            current = exact
    except OSError as exc:
        raise BranchError("Unable to inspect review branch ref names") from exc
    return target_ref


def _ref_oid(repo: Repository, ref: str) -> str | None:
    existence = _git(repo, "show-ref", "--exists", ref, check=False)
    if existence.returncode == 2:
        return None
    if existence.returncode != 0:
        raise BranchError("Unable to inspect the review branch ref")
    result = _git(repo, "show-ref", "--verify", "--hash", ref, check=False)
    if result.returncode != 0:
        raise BranchError("Unable to read the review branch ref")
    return _decode_oid(result, "branch commit identifier")


def _commit_parent_and_tree(repo: Repository, commit: str) -> tuple[str | None, str]:
    result = _git(repo, "rev-list", "--parents", "-n", "1", commit)
    try:
        fields = result.stdout.decode("ascii", "strict").split()
    except UnicodeDecodeError as exc:
        raise BranchError("Git returned an invalid commit record") from exc
    if not fields or fields[0] != commit or len(fields) not in {1, 2}:
        raise BranchError("Review branch commit must have at most one parent")
    tree = _decode_oid(_git(repo, "rev-parse", "--verify", f"{commit}^{{tree}}"), "tree identifier")
    return (fields[1] if len(fields) == 2 else None), tree


def _commit_timestamp(repo: Repository, commit: str) -> str:
    """Return the committer time of a commit, in seconds since the epoch."""
    raw = _git(repo, "cat-file", "commit", commit).stdout
    for line in raw.split(b"\n\n", 1)[0].split(b"\n"):
        if line.startswith(b"committer "):
            fields = line.rsplit(b" ", 2)
            if len(fields) == 3 and fields[1].isdigit():
                return fields[1].decode("ascii")
    raise BranchError("Git returned an invalid commit record")


def _file_fingerprints(
    repo: Repository,
    entries: dict[str, tuple[str, str, str, int | None]],
    edited_paths: set[str] | None = None,
) -> list[dict[str, Any]]:
    results = []
    for path, (mode, kind, object_id, expected_size) in sorted(entries.items()):
        if edited_paths is not None and path not in edited_paths:
            continue
        if mode not in {"100644", "100755"} or kind != "blob":
            continue
        blob = _git(repo, "cat-file", "blob", object_id).stdout
        if expected_size is None or len(blob) != expected_size:
            raise BranchError("Git blob size did not match its tree entry")
        results.append(
            {
                "path": path,
                "mode": mode,
                "blob": object_id,
                "size": expected_size,
                "sha256": hashlib.sha256(blob).hexdigest(),
            }
        )
    return results


def create_review_branch(
    repo: Repository,
    revision: str,
    run_id: str,
    edits: list[dict[str, Any]],
    *,
    self_host: self_host_policy.Grant | None = None,
    snapshot_preflight: bool = False,
) -> dict[str, Any]:
    """Commit approved structured edits on ``factory/<run_id>`` from revision.

    Only the temporary index is changed. The existing branch, index, and
    worktree remain untouched. A retry reuses an existing branch only when its
    commit has the same one-parent ancestry and exact tree.
    """

    if not isinstance(repo, Repository):
        raise BranchError("repo must be a Repository")
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
        raise BranchError("run_id must be 32 lowercase hexadecimal characters")
    if type(snapshot_preflight) is not bool:
        raise BranchError("snapshot_preflight must be a boolean")
    base_commit = _resolve_revision(repo, revision)
    normalized, base_entries = _normalized_edits(
        repo, base_commit, edits, self_host=self_host
    )
    if self_host is not None:
        _validate_scoped_edits(repo, base_commit, edits, normalized, base_entries, self_host)
    branch = f"factory/{run_id}"
    ref = _branch_ref(repo, branch)
    index_dir = Path(tempfile.mkdtemp(prefix="factory-index-"))
    index_file = index_dir / "index"
    try:
        _git(repo, "read-tree", base_commit, index_file=index_file)
        edit_records = bytearray()
        edited_paths: set[str] = set()
        for edit in normalized:
            path_bytes = edit["path"].encode("utf-8", "strict")
            edited_paths.add(edit["path"])
            if edit["content"] is None:
                object_id = "0" * len(base_commit)
                edit_records.extend(b"0 " + object_id.encode("ascii") + b"\t" + path_bytes + b"\0")
                continue
            raw = edit["content"].encode("utf-8", "strict")
            object_id = _decode_oid(
                _git(repo, "hash-object", "-w", "--no-filters", "--stdin", input_bytes=raw),
                "blob identifier",
            )
            edit_records.extend(
                edit["mode"].encode("ascii")
                + b" "
                + object_id.encode("ascii")
                + b"\t"
                + path_bytes
                + b"\0"
            )
        if edit_records:
            updated_index = _git(
                repo,
                "update-index",
                "-z",
                "--index-info",
                input_bytes=bytes(edit_records),
                index_file=index_file,
                check=False,
            )
            if updated_index.returncode != 0 or updated_index.stderr.strip():
                raise BranchError(
                    "Git rejected or warned about an edit path while updating the index",
                    reason_code="git_index_rejected",
                )
        tree = _decode_oid(_git(repo, "write-tree", index_file=index_file), "tree identifier")

        expected_entries = dict(base_entries)
        for edit in normalized:
            if edit["content"] is None:
                expected_entries.pop(edit["path"], None)
                continue
            content_bytes = edit["content"].encode("utf-8", "strict")
            blob_id = _decode_oid(
                _git(repo, "hash-object", "--no-filters", "--stdin", input_bytes=content_bytes),
                "blob identifier",
            )
            expected_entries[edit["path"]] = (
                edit["mode"], "blob", blob_id, len(content_bytes)
            )
        if snapshot_preflight:
            _check_snapshot_capacity(repo, tree)
        written_entries = _tree_entries(repo, tree)
        if written_entries != expected_entries:
            raise BranchError(
                "Git index tree differs from the exact requested path, mode, and blob set",
                reason_code="git_tree_mismatch",
            )

        existing = _ref_oid(repo, ref)
        if existing is not None:
            parent, existing_tree = _commit_parent_and_tree(repo, existing)
            if parent != base_commit or existing_tree != tree:
                raise BranchError("Review branch exists with a different parent or tree")
            commit = existing
        else:
            # Not the current time: identical content must give an identical commit,
            # or a blocked candidate passes the replay refusal when it is rebuilt.
            epoch = _commit_timestamp(repo, base_commit)
            identity = {
                "GIT_AUTHOR_NAME": "Factory",
                "GIT_AUTHOR_EMAIL": "factory@localhost",
                "GIT_COMMITTER_NAME": "Factory",
                "GIT_COMMITTER_EMAIL": "factory@localhost",
                "GIT_AUTHOR_DATE": f"@{epoch} +0000",
                "GIT_COMMITTER_DATE": f"@{epoch} +0000",
            }
            candidate = _decode_oid(
                _git(
                    repo,
                    "commit-tree",
                    tree,
                    "-p",
                    base_commit,
                    "-m",
                    f"Factory review {run_id}",
                    env_overrides=identity,
                ),
                "review commit identifier",
            )
            zero_oid = "0" * len(base_commit)
            updated = _git(repo, "update-ref", ref, candidate, zero_oid, check=False)
            if updated.returncode == 0:
                commit = candidate
            else:
                # Another process may have installed the same valid review ref.
                current = _ref_oid(repo, ref)
                if current is None:
                    raise BranchError("Unable to create the review branch")
                parent, current_tree = _commit_parent_and_tree(repo, current)
                if parent != base_commit or current_tree != tree:
                    raise BranchError("Review branch was concurrently created with different content")
                commit = current

        final_entries = _tree_entries(repo, commit)
        _validate_tree_paths(final_entries)
        result = {
            "branch": branch,
            "commit": commit,
            "revision": base_commit,
            "tree": tree,
            "edits": _file_fingerprints(repo, final_entries, edited_paths),
            "deleted_paths": sorted(
                edit["path"] for edit in normalized if edit["content"] is None
            ),
        }
        if self_host is not None:
            result["delta_sha256"] = scoped_delta_digest(normalized)
        return result
    finally:
        shutil.rmtree(index_dir, ignore_errors=True)


def check_scoped_branch(
    repo: Repository,
    revision: str,
    run_id: str,
    branch_result: dict[str, Any],
    edits: list[dict[str, Any]],
    grant: self_host_policy.Grant,
) -> dict[str, Any]:
    """Recheck the exact approved delta against the committed review branch."""
    if not isinstance(repo, Repository):
        raise BranchError("repo must be a Repository")
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
        raise BranchError("run_id must be 32 lowercase hexadecimal characters")
    if not isinstance(branch_result, dict):
        raise BranchError("branch_result must be a mapping")
    normalized = validate_edits(repo, revision, edits, self_host=grant)
    base_commit = _resolve_revision(repo, revision)
    if base_commit != grant.base_revision:
        raise BranchError("Scoped branch revision differs from the granted base")
    branch_name = f"factory/{run_id}"
    ref = _branch_ref(repo, branch_name)
    commit = branch_result.get("commit")
    if (
        branch_result.get("branch") != branch_name
        or branch_result.get("revision") != base_commit
        or not isinstance(commit, str)
        or not _OID_RE.fullmatch(commit)
        or _ref_oid(repo, ref) != commit
    ):
        raise BranchError("Scoped branch result does not identify the pinned review branch")
    parent, tree = _commit_parent_and_tree(repo, commit)
    if parent != base_commit or branch_result.get("tree") != tree:
        raise BranchError("Scoped branch has a mismatched parent or tree")

    base_entries = _tree_entries(repo, base_commit)
    final_entries = _tree_entries(repo, commit)
    _validate_tree_paths(final_entries)
    expected_records = scoped_delta_records(normalized)
    expected_paths = {item["path"] for item in expected_records}
    changed_paths = {
        path
        for path in set(base_entries) | set(final_entries)
        if base_entries.get(path) != final_entries.get(path)
    }
    if changed_paths != expected_paths:
        raise BranchError("Scoped review branch contains an unapproved added, changed, or deleted path")
    total_bytes = 0
    actual_records = []
    for path in sorted(changed_paths):
        entry = final_entries.get(path)
        if entry is None:
            raise BranchError("Scoped review branch cannot delete a file")
        mode, kind, blob_id, size = entry
        if mode not in {"100644", "100755"} or kind != "blob" or size is None:
            raise BranchError("Scoped review branch contains a non-regular file")
        if size > MAX_EDIT_BLOB_BYTES:
            raise BranchError("Scoped review branch edit exceeds the per-file byte limit")
        total_bytes += size
        if total_bytes > MAX_EDIT_TOTAL_BYTES:
            raise BranchError("Scoped review branch exceeds the total byte limit")
        raw = _git(repo, "cat-file", "blob", blob_id).stdout
        if len(raw) != size:
            raise BranchError("Scoped review blob size does not match its tree entry")
        try:
            content = raw.decode("utf-8", "strict")
        except UnicodeDecodeError as exc:
            raise BranchError("Scoped review branch contains a non-UTF-8 blob") from exc
        if sources._contains_obvious_secret(content, path):
            raise BranchError(f"Scoped review branch contains a secret pattern: {path!r}")
        actual_records.append(
            {
                "path": path,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "size": len(raw),
                "mode": mode,
            }
        )
    actual_records.sort(key=lambda item: item["path"])
    if actual_records != expected_records:
        raise BranchError("Scoped review branch bytes or modes differ from the approved edits")
    expected_digest = scoped_delta_digest(normalized)
    if branch_result.get("delta_sha256") != expected_digest:
        raise BranchError("Scoped branch result has a mismatched approved delta digest")
    expected_fingerprints = _file_fingerprints(repo, final_entries, expected_paths)
    if branch_result.get("edits") != expected_fingerprints or branch_result.get("deleted_paths") != []:
        raise BranchError("Scoped branch result metadata does not match the committed delta")
    return {
        "revision": base_commit,
        "commit": commit,
        "tree": tree,
        "delta_sha256": expected_digest,
        "edits": actual_records,
    }


def scoped_source_context(
    repo: Repository,
    revision: str,
    grant: self_host_policy.Grant,
    *,
    max_bytes: int,
    allow_omissions: bool = False,
) -> list[dict[str, Any]]:
    """Read only the grant's pinned regular UTF-8 blobs, within a byte cap.

    When ``allow_omissions`` is true, blobs that exceed a known byte limit are
    represented by whole-file omission records. Other validation failures
    continue to raise ``BranchError``.
    """
    if not isinstance(repo, Repository):
        raise BranchError("repo must be a Repository")
    if not isinstance(grant, self_host_policy.Grant):
        raise BranchError("grant must be a loaded Grant")
    if (
        not isinstance(max_bytes, int)
        or isinstance(max_bytes, bool)
        or max_bytes < 1
        or max_bytes > MAX_EDIT_TOTAL_BYTES
    ):
        raise BranchError("max_bytes must be a positive bounded integer")
    if type(allow_omissions) is not bool:
        raise BranchError("allow_omissions must be a boolean")
    try:
        grant.check(repo, revision)
    except self_host_policy.SelfHostError as exc:
        raise BranchError(str(exc)) from exc
    commit = _resolve_revision(repo, revision)
    entries = _tree_entries(repo, commit)
    result: list[dict[str, Any]] = []
    total_bytes = 0
    for path in grant.paths:
        if _scoped_hard_denied(path):
            raise BranchError(f"Grant includes a hard-denied context path: {path!r}")
        entry = entries.get(path)
        if entry is None:
            if path in _SELF_HOST_MODULE_PATHS:
                raise BranchError("Granted self-host module is absent from the pinned revision")
            result.append({"path": path, "blob": None, "content": None})
            continue
        mode, kind, blob_id, size = entry
        if mode not in {"100644", "100755"} or kind != "blob" or size is None:
            raise BranchError(f"Granted context path is not a regular blob: {path!r}")
        per_file_limit = (
            min(max_bytes, MAX_EDIT_BLOB_BYTES)
            if allow_omissions
            else MAX_EDIT_BLOB_BYTES
        )
        if size > per_file_limit:
            if allow_omissions:
                result.append(
                    {
                        "path": path,
                        "blob": blob_id,
                        "content": None,
                        "omission_reason": "serialized_source_context_byte_limit",
                    }
                )
                continue
            raise BranchError(f"Granted context blob exceeds the per-file limit: {path!r}")
        if not allow_omissions and total_bytes + size > max_bytes:
            raise BranchError("Granted context exceeds max_bytes")
        raw = _git(repo, "cat-file", "blob", blob_id).stdout
        if len(raw) != size:
            raise BranchError("Granted context blob size does not match its tree entry")
        if b"\0" in raw:
            raise BranchError("Granted context blob contains a binary NUL byte")
        try:
            content = raw.decode("utf-8", "strict")
        except UnicodeDecodeError as exc:
            raise BranchError(f"Granted context blob is not UTF-8 text: {path!r}") from exc
        if sources._contains_obvious_secret(content, path):
            raise BranchError(f"Granted context contains a secret pattern: {path!r}")
        result.append({"path": path, "blob": blob_id, "content": content})
        if not allow_omissions:
            total_bytes += size
    return result


def _validate_export_tree(
    repo: Repository, entries: dict[str, tuple[str, str, str, int | None]]
) -> tuple[int, list[dict[str, Any]]]:
    _validate_tree_paths(entries)
    total_bytes = 0
    metadata = []
    for path, (mode, kind, object_id, expected_size) in sorted(entries.items()):
        if mode not in {"100644", "100755"} or kind != "blob":
            raise BranchError(f"Snapshot contains a non-regular file: {path!r}")
        if sources._is_sensitive_path(path):
            raise BranchError(f"Snapshot contains a sensitive-looking path: {path!r}")
        if expected_size is None:
            raise BranchError(f"Snapshot has no verified size for {path!r}")
        total_bytes += expected_size
        if total_bytes > MAX_SNAPSHOT_TOTAL_BYTES:
            raise BranchError("Snapshot exceeds the total byte limit")
        if len(metadata) >= MAX_SNAPSHOT_FILES:
            raise BranchError("Snapshot exceeds the file-count limit")
        metadata.append(
            {
                "path": path,
                "mode": mode,
                "blob": object_id,
                "size": expected_size,
            }
        )

    # All tree-reported sizes pass the total cap before any blob content is read.
    for item in metadata:
        blob = _git(repo, "cat-file", "blob", item["blob"]).stdout
        if len(blob) != item["size"]:
            raise BranchError("Git blob size did not match its tree entry")
        if sources._contains_obvious_secret(blob.decode("utf-8", "ignore"), item["path"]):
            raise BranchError(f"Snapshot contains content matching a secret pattern: {item['path']!r}")
        item["sha256"] = hashlib.sha256(blob).hexdigest()
        item["content"] = blob
    return total_bytes, metadata


def export_snapshot(
    repo: Repository,
    branch_result: dict[str, Any],
    destination: Path,
    *,
    self_host: self_host_policy.Grant | None = None,
    expected_edits: list[dict[str, Any]] | None = None,
) -> Path:
    """Export the verified committed review branch into a new directory.

    Contents are read from Git objects, never from the mutable worktree. The
    caller owns the destination's private parent; exported directories and
    files receive traversal/read bits so a non-root read-only container can
    use the mounted snapshot.
    """

    if not isinstance(repo, Repository):
        raise BranchError("repo must be a Repository")
    if not isinstance(branch_result, dict):
        raise BranchError("branch_result must be a mapping")
    if not isinstance(destination, Path) or not destination.is_absolute():
        raise BranchError("destination must be an absolute pathlib.Path")
    if self_host is None:
        if expected_edits is not None:
            raise BranchError("expected_edits requires a self-host grant")
    else:
        if expected_edits is None:
            raise BranchError("Scoped snapshot export requires the approved expected_edits")
        scoped_branch_name = branch_result.get("branch")
        if not isinstance(scoped_branch_name, str) or not _BRANCH_RE.fullmatch(scoped_branch_name):
            raise BranchError("Scoped snapshot branch name is invalid")
        check_scoped_branch(
            repo,
            branch_result.get("revision"),
            scoped_branch_name.split("/", 1)[1],
            branch_result,
            expected_edits,
            self_host,
        )
    branch = branch_result.get("branch")
    branch_ref = _branch_ref(repo, branch)
    revision = branch_result.get("revision")
    commit = branch_result.get("commit")
    expected_tree = branch_result.get("tree")
    if not isinstance(revision, str) or not _OID_RE.fullmatch(revision):
        raise BranchError("branch result has an invalid pinned revision")
    if not isinstance(commit, str) or not _OID_RE.fullmatch(commit):
        raise BranchError("branch result has an invalid commit")
    if not isinstance(expected_tree, str) or not _OID_RE.fullmatch(expected_tree):
        raise BranchError("branch result has an invalid tree")
    _resolve_revision(repo, revision)
    if _ref_oid(repo, branch_ref) != commit:
        raise BranchError("Review branch ref no longer matches the branch result")
    parent, actual_tree = _commit_parent_and_tree(repo, commit)
    if parent != revision or actual_tree != expected_tree:
        raise BranchError("Review branch commit does not match its pinned parent and tree")
    return _export_commit_snapshot(repo, commit, destination)


def export_revision_snapshot(
    repo: Repository,
    revision: str,
    destination: Path,
) -> Path:
    """Export one exact pinned commit through the validated Git snapshot writer."""
    if not isinstance(repo, Repository):
        raise BranchError("repo must be a Repository")
    if not isinstance(revision, str) or not _OID_RE.fullmatch(revision):
        raise BranchError("revision must be a full Git object identifier")
    if not isinstance(destination, Path) or not destination.is_absolute():
        raise BranchError("destination must be an absolute pathlib.Path")
    commit = _resolve_revision(repo, revision)
    if commit != revision:
        raise BranchError("revision did not resolve to the exact pinned commit")
    return _export_commit_snapshot(repo, commit, destination)


def export_candidate_snapshot(
    repo: Repository,
    revision: str,
    edits: list[dict[str, Any]],
    destination: Path,
) -> Path:
    """Export a pinned commit with validated edits on top, without a branch or a Git object.

    ``edits`` must be what ``validate_edits`` returned for this revision.
    """
    target = export_revision_snapshot(repo, revision, destination)
    # Deletions first: a file may become a directory, or the reverse.
    for edit in edits:
        if edit["content"] is not None:
            continue
        path = target.joinpath(*edit["path"].split("/"))
        path.unlink()
        parent = path.parent
        while parent != target and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent
    for edit in edits:
        if edit["content"] is None:
            continue
        parts = edit["path"].split("/")
        directory = target
        for part in parts[:-1]:
            directory = directory / part
            if directory.is_symlink():
                raise BranchError("Snapshot directory must not be a link")
            directory.mkdir(exist_ok=True)
            os.chmod(directory, 0o755)
        path = directory / parts[-1]
        path.unlink(missing_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags, 0o600), "wb") as output:
            output.write(edit["content"].encode("utf-8", "strict"))
        os.chmod(path, 0o755 if edit["mode"] == "100755" else 0o644)
    return target


def _export_commit_snapshot(repo: Repository, commit: str, destination: Path) -> Path:
    """Write validated Git blobs with the common snapshot policy and permissions."""
    _check_snapshot_capacity(repo, commit)
    entries = _tree_entries(repo, commit)
    _total_bytes, metadata = _validate_export_tree(repo, entries)

    try:
        parent_dir = destination.parent.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise BranchError("Destination parent does not exist") from exc
    if not parent_dir.is_dir():
        raise BranchError("Destination parent must be a directory")
    target = parent_dir / destination.name
    if target.exists() or target.is_symlink():
        raise BranchError("Destination must not already exist")
    common_dir_text = _git(repo, "rev-parse", "--git-common-dir").stdout.decode().strip()
    common_dir = Path(common_dir_text)
    if not common_dir.is_absolute():
        common_dir = repo.root / common_dir
    repository_paths = (repo.root, common_dir.resolve(), *([repo.main_root] if repo.main_root else []))
    for protected in repository_paths:
        try:
            target.relative_to(protected)
        except ValueError:
            continue
        raise BranchError("Destination must be outside the repository and Git metadata")

    created = False
    try:
        target.mkdir(mode=0o700)
        created = True
        for item in metadata:
            path = target.joinpath(*item["path"].split("/"))
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # The tree was validated and the root starts private, so no repo
            # symlink or preexisting destination component is followed here.
            blob = item["content"]
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            descriptor = os.open(path, flags, 0o600)
            with os.fdopen(descriptor, "wb") as output:
                output.write(blob)
            os.chmod(path, 0o755 if item["mode"] == "100755" else 0o644)
        for directory, _subdirs, _files in os.walk(target, topdown=False):
            os.chmod(directory, 0o755)
        return target
    except Exception:
        if created:
            shutil.rmtree(target, ignore_errors=True)
        raise
