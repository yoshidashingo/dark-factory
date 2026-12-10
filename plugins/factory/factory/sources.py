"""Read-only access to committed repository sources and related issue data.

All repository source reads use Git object IDs from a commit tree. The working
tree is never opened, and parsing is static: source files are not imported or
executed. Limits below bound the data exposed to later factory stages.
"""

from __future__ import annotations

import ast
import bisect
import hashlib
import json
import os
import posixpath
import re
import subprocess
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit


DEFAULT_COMMAND_TIMEOUT = 10.0
MAX_SOURCE_FILES = 2_000
MAX_BLOB_BYTES = 1_048_576
MAX_TOTAL_BYTES = 16_777_216
MAX_EXCERPT_CHARS = 4_000
MAX_FIXTURE_BYTES = 1_048_576
MAX_GRAPH_EDGES = 20_000
MAX_QUERY_HITS = 50
MAX_OMISSION_DETAILS = 2_000
GRAPH_SCHEMA_VERSION = 2

_GIT_OBJECT_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_GITHUB_COMPONENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_ISSUE_REF_RE = re.compile(
    r"(?P<owner>[A-Za-z0-9][A-Za-z0-9_.-]*)/"
    r"(?P<repo>[A-Za-z0-9][A-Za-z0-9_.-]*)#(?P<number>[0-9]+)\Z"
)
_MARKDOWN_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)]+)\)")
_ATX_HEADING_RE = re.compile(r"^ {0,3}#{1,6}(?:[ \t]+|$)")
_LIST_ITEM_RE = re.compile(r"^ {0,3}(?:[-+*](?:[ \t]+|$)|[0-9]{1,9}[.)](?:[ \t]+|$))")
_THEMATIC_BREAK_RE = re.compile(r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_SECRET_WORD_RE = re.compile(
    r"(?:^|[._-])(credentials?|secrets?|tokens?|password|passwd)(?:$|[._-])"
)
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?"
    r"PRIVATE "
    r"KEY-----|"
    r"-----BEGIN ENCRYPTED "
    r"PRIVATE "
    r"KEY-----"
)
_RECOGNIZABLE_TOKEN_RES = (
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
)
_QUOTED_CREDENTIAL_RE = re.compile(
    r"(?im)(?:^|[\s,{])(?:[\"']?)(?:api[_-]?key|access[_-]?token|auth[_-]?token|"
    r"refresh[_-]?token|client[_-]?secret|credentials?|private[_-]?key|"
    r"password|passwd|secret|token|aws_secret_access_key)"
    r"(?:[\"']?)\s*[:=]\s*([\"'])([^\"'\r\n]{8,})\1"
)
_PLACEHOLDER_SECRET_RE = re.compile(
    r"^(?:changeme|change[-_ ]?me|example|dummy|placeholder|replace[-_ ]?me|"
    r"todo|your[-_ ]?.*|x+|\*+|<[^>]+>)$",
    re.IGNORECASE,
)
_SENSITIVE_BASENAMES = {
    ".dockerconfigjson",
    ".git-credentials",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "authorized_keys",
    "credentials",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "id_rsa",
    "private_key",
    "private.key",
    "secrets",
    "service-account.json",
    "service-account-key.json",
}
_SENSITIVE_SUFFIXES = {
    ".asc",
    ".gpg",
    ".jks",
    ".key",
    ".keystore",
    ".pem",
    ".p12",
    ".pfx",
    ".tfstate",
}


class SourceError(ValueError):
    """Raised when a source reference is invalid or cannot be read safely."""


_PROVENANCE_CLASSIFICATIONS = {
    "python-import": "INFERRED",
    "markdown-link": "EXTRACTED",
    "markdown-directory-index": "INFERRED",
    "markdown-wiki-path": "EXTRACTED",
    "markdown-wiki-resolution": "INFERRED",
}


def graph_provenance(value: Any) -> dict[str, str] | None:
    """Return a fresh, allowlisted graph provenance pair, if valid."""

    if not isinstance(value, dict):
        return None
    method = value.get("method")
    classification = value.get("classification")
    if not isinstance(method, str) or not isinstance(classification, str):
        return None
    if _PROVENANCE_CLASSIFICATIONS.get(method) != classification:
        return None
    return {"classification": classification, "method": method}


def git_run(
    root: Path | str,
    *args: str,
    timeout: float = DEFAULT_COMMAND_TIMEOUT,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    """Run Git with an argv vector in ``root`` and a bounded timeout.

    ``check=False`` returns non-zero statuses to the caller; all launch and
    timeout failures are normalized to :class:`SourceError`.
    """

    try:
        cwd = Path(root).expanduser().resolve(strict=True)
        environment = os.environ.copy()
        for key in (
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_COMMON_DIR",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_NAMESPACE",
            "GIT_CONFIG",
            "GIT_CONFIG_COUNT",
            "GIT_CONFIG_PARAMETERS",
            "GIT_CONFIG_GLOBAL",
            "GIT_CONFIG_SYSTEM",
        ):
            environment.pop(key, None)
        environment["GIT_NO_LAZY_FETCH"] = "1"
        result = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(cwd), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        raise SourceError("Git command could not be completed") from exc
    if check and result.returncode != 0:
        command = args[0] if args else "command"
        raise SourceError(f"Git {command} failed")
    return result


class Repository:
    """A repository snapshot handle whose revision is captured at creation.

    ``state_dir`` is a non-created directory under Git's common metadata
    directory, so linked worktrees share the same future state location.
    """

    __slots__ = ("root", "state_dir", "_revision", "_sealed")

    def __setattr__(self, name: str, value: Any) -> None:
        if getattr(self, "_sealed", False):
            raise AttributeError("Repository snapshots are immutable")
        object.__setattr__(self, name, value)

    def __init__(self, working_dir: Path | str):
        try:
            candidate = Path(working_dir).expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise SourceError("Repository path does not exist") from exc
        if not candidate.is_dir():
            raise SourceError("Repository path must be a directory")

        root_result = git_run(candidate, "rev-parse", "--show-toplevel")
        try:
            root = Path(root_result.stdout.decode("utf-8", "strict").strip()).resolve(strict=True)
        except (UnicodeDecodeError, OSError, RuntimeError) as exc:
            raise SourceError("Git returned an invalid repository root") from exc
        if not root.is_dir():
            raise SourceError("Git repository root is not a directory")

        common_result = git_run(root, "rev-parse", "--git-common-dir")
        try:
            common_raw = common_result.stdout.decode("utf-8", "strict").strip()
            common_path = Path(common_raw)
            if not common_path.is_absolute():
                common_path = root / common_path
            common_dir = common_path.resolve(strict=True)
        except (UnicodeDecodeError, OSError, RuntimeError) as exc:
            raise SourceError("Git returned an invalid common metadata directory") from exc

        revision_result = git_run(
            root,
            "rev-parse",
            "--verify",
            "--end-of-options",
            "HEAD^{commit}",
        )
        try:
            revision = revision_result.stdout.decode("ascii", "strict").strip()
        except UnicodeDecodeError as exc:
            raise SourceError("Git returned an invalid revision") from exc
        if not _GIT_OBJECT_RE.fullmatch(revision):
            raise SourceError("Git returned an invalid revision")

        self.root = root
        self.state_dir = common_dir / "dark-factory"
        self._revision = revision
        self._sealed = True

    @property
    def revision(self) -> str:
        """The immutable HEAD commit hash captured at construction time."""

        return self._revision


def analyze(repo: Repository, revision: str) -> dict[str, Any]:
    """Return bounded text excerpts for regular files in a committed tree.

    Git tree entries, blob sizes, and blob objects are used directly. Symlinks,
    submodules, binary or non-UTF-8 blobs, credential-named paths, files with
    obvious secret patterns, and files beyond the caps are omitted and counted
    in ``summary``. The content checks are narrow best-effort filters, not a
    complete secret scan.
    """

    if not isinstance(repo, Repository):
        raise SourceError("repo must be a Repository")
    if not isinstance(revision, str) or not revision or "\x00" in revision:
        raise SourceError("revision must be a non-empty Git revision")
    commit_result = git_run(
        repo.root,
        "rev-parse",
        "--verify",
        "--end-of-options",
        f"{revision}^{{commit}}",
    )
    try:
        resolved_revision = commit_result.stdout.decode("ascii", "strict").strip()
    except UnicodeDecodeError as exc:
        raise SourceError("Git returned an invalid revision") from exc
    if not _GIT_OBJECT_RE.fullmatch(resolved_revision):
        raise SourceError("Git returned an invalid revision")

    tree_result = git_run(repo.root, "ls-tree", "-r", "-l", "-z", "--full-tree", resolved_revision)
    files: list[dict[str, Any]] = []
    omissions: dict[str, int] = {}
    omission_details: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    scanned_bytes = 0
    included_bytes = 0
    tracked_entries = 0
    truncated_excerpts = 0

    def omit(reason: str, path: str | None, *, raw_path: bytes | None = None, size: int | None = None) -> None:
        _count(omissions, reason)
        if len(omission_details) >= MAX_OMISSION_DETAILS:
            return
        detail: dict[str, Any] = {"reason": reason}
        if path is not None:
            detail["path"] = path
        elif raw_path is not None:
            detail["path_bytes_hex"] = raw_path.hex()
        if size is not None:
            detail["size"] = size
        omission_details.append(detail)

    for record in tree_result.stdout.split(b"\0"):
        if not record:
            continue
        tracked_entries += 1
        metadata, separator, raw_path = record.partition(b"\t")
        if not separator:
            raise SourceError("Git returned an invalid tree entry")
        try:
            fields = metadata.decode("ascii", "strict").split()
            path = raw_path.decode("utf-8", "strict")
        except UnicodeDecodeError:
            omit("invalid_path_encoding", None, raw_path=raw_path)
            continue
        if len(fields) != 4:
            raise SourceError("Git returned an invalid tree entry")
        mode, kind, object_id, size_text = fields
        if path in seen_paths:
            continue
        seen_paths.add(path)
        if not _safe_relative_path(path):
            omit("invalid_path", path)
            continue
        if mode not in {"100644", "100755"} or kind != "blob":
            parsed_size = int(size_text) if size_text.isdecimal() else None
            omit("non_regular_file", path, size=parsed_size)
            continue
        if _is_sensitive_path(path):
            omit("sensitive_name", path)
            continue
        if not _GIT_OBJECT_RE.fullmatch(object_id):
            raise SourceError("Git returned an invalid blob identifier")
        try:
            size = int(size_text)
        except ValueError as exc:
            raise SourceError("Git returned an invalid blob size") from exc
        if size < 0:
            raise SourceError("Git returned an invalid blob size")
        if size > MAX_BLOB_BYTES:
            omit("blob_size_limit", path, size=size)
            continue
        if len(files) >= MAX_SOURCE_FILES:
            omit("file_count_limit", path, size=size)
            continue
        if scanned_bytes + size > MAX_TOTAL_BYTES:
            omit("total_size_limit", path, size=size)
            continue

        blob_result = git_run(repo.root, "cat-file", "blob", object_id)
        blob = blob_result.stdout
        if len(blob) != size:
            raise SourceError("Git blob size did not match its tree entry")
        scanned_bytes += size
        if b"\0" in blob:
            omit("binary", path, size=size)
            continue
        try:
            text = blob.decode("utf-8", "strict")
        except UnicodeDecodeError:
            omit("non_utf8_text", path, size=size)
            continue
        if _contains_obvious_secret(text):
            omit("obvious_secret_content", path, size=size)
            continue
        excerpt = text[:MAX_EXCERPT_CHARS]
        excerpt_truncated = len(text) > MAX_EXCERPT_CHARS
        if excerpt_truncated:
            truncated_excerpts += 1
        included_bytes += size
        files.append(
            {
                "path": path,
                "blob": object_id,
                "size": size,
                "excerpt": excerpt,
                "excerpt_truncated": excerpt_truncated,
                "excerpt_lines": excerpt.count("\n") + (1 if excerpt else 0),
            }
        )

    omitted_files = sum(omissions.values())
    return {
        "revision": resolved_revision,
        "files": files,
        "summary": {
            "tracked_entries": tracked_entries,
            "included_files": len(files),
            "omitted_files": omitted_files,
            "omissions": dict(sorted(omissions.items())),
            "omission_details": omission_details,
            "omission_details_truncated": max(0, omitted_files - len(omission_details)),
            "scanned_blob_bytes": scanned_bytes,
            "included_text_bytes": included_bytes,
            "truncated_excerpts": truncated_excerpts,
            "caps": {
                "source_files": MAX_SOURCE_FILES,
                "blob_bytes": MAX_BLOB_BYTES,
                "total_bytes": MAX_TOTAL_BYTES,
                "excerpt_chars": MAX_EXCERPT_CHARS,
            },
        },
    }


def validate_committed_paths(repo: Repository, revision: str) -> dict[str, Any]:
    """Report Windows-incompatible paths and sibling names that collide.

    Collision keys use NFC normalization followed by case folding. The
    function reads only committed tree names and does not rename or stage files.
    """

    if not isinstance(repo, Repository):
        raise SourceError("repo must be a Repository")
    if not isinstance(revision, str) or not revision or "\x00" in revision:
        raise SourceError("revision must be a non-empty Git revision")
    commit_result = git_run(
        repo.root,
        "rev-parse",
        "--verify",
        "--end-of-options",
        f"{revision}^{{commit}}",
    )
    try:
        resolved_revision = commit_result.stdout.decode("ascii", "strict").strip()
    except UnicodeDecodeError as exc:
        raise SourceError("Git returned an invalid revision") from exc
    if not _GIT_OBJECT_RE.fullmatch(resolved_revision):
        raise SourceError("Git returned an invalid revision")

    tree_result = git_run(repo.root, "ls-tree", "-r", "-z", "--full-tree", resolved_revision)
    violations: list[dict[str, Any]] = []
    collision_groups: dict[tuple[str, str], dict[str, str]] = {}
    path_count = 0
    for record in tree_result.stdout.split(b"\0"):
        if not record:
            continue
        _, separator, raw_path = record.partition(b"\t")
        if not separator:
            raise SourceError("Git returned an invalid tree entry")
        path_count += 1
        try:
            path = raw_path.decode("utf-8", "strict")
        except UnicodeDecodeError:
            violations.append({"path_bytes_hex": raw_path.hex(), "reason": "invalid_path_encoding"})
            continue
        components = path.split("/")
        if (
            not path
            or path.startswith("/")
            or "\x00" in path
            or any(component in {"", ".", ".."} for component in path.split("/"))
        ):
            violations.append({"path": path, "reason": "invalid_relative_path"})
            continue
        parent_key = ""
        for component in components:
            for reason in _windows_component_violations(component):
                violations.append({"path": path, "component": component, "reason": reason})
            normalized_component = _windows_collision_key(component)
            siblings = collision_groups.setdefault((parent_key, normalized_component), {})
            siblings[component] = path
            parent_key = f"{parent_key}/{normalized_component}"

    collisions = []
    for (parent_key, normalized_component), siblings in sorted(collision_groups.items()):
        names = sorted(siblings)
        if len(names) > 1:
            paths = sorted({siblings[name] for name in names})
            collisions.append(
                {
                    "paths": paths,
                    "normalized_component": normalized_component,
                    "parent": parent_key,
                    "reason": "case_or_unicode_normalization_collision",
                }
            )
    violations.sort(key=lambda item: (item.get("path", item.get("path_bytes_hex", "")), item["reason"]))
    return {
        "revision": resolved_revision,
        "path_count": path_count,
        "valid": not violations and not collisions,
        "violations": violations,
        "collisions": collisions,
    }


def build_graph(analysis: dict[str, Any]) -> dict[str, Any]:
    """Build a small evidence-backed file graph without executing source code.

    ``analysis`` is expected to be an integrity-checked artifact produced by
    :func:`analyze`; its revision, blob IDs, paths, and excerpt bounds are
    checked again here before deriving graph evidence.

    Python imports are read with :mod:`ast`; Markdown links and wiki links are
    resolved against paths included in the analyzed snapshot. Test-file imports
    are labeled ``tests``. Every edge carries the source commit, path, line,
    and a bounded provenance classification. Wiki aliases and anchors resolve
    to whole-file nodes; heading-level targets are not modeled.
    """

    if not isinstance(analysis, dict):
        raise SourceError("analysis must be a mapping")
    revision = analysis.get("revision")
    entries = analysis.get("files")
    if not isinstance(revision, str) or not _GIT_OBJECT_RE.fullmatch(revision):
        raise SourceError("analysis has an invalid revision")
    if not isinstance(entries, list):
        raise SourceError("analysis files must be a list")
    if len(entries) > MAX_SOURCE_FILES:
        raise SourceError("analysis exceeds the source file limit")

    files: dict[str, dict[str, Any]] = {}
    total_size = 0
    for entry in entries:
        if not isinstance(entry, dict):
            raise SourceError("analysis contains an invalid file entry")
        path = entry.get("path")
        blob = entry.get("blob")
        size = entry.get("size")
        excerpt = entry.get("excerpt")
        if (
            not isinstance(path, str)
            or not _safe_relative_path(path)
            or not isinstance(blob, str)
            or not _GIT_OBJECT_RE.fullmatch(blob)
            or not isinstance(size, int)
            or isinstance(size, bool)
            or size < 0
            or size > MAX_BLOB_BYTES
            or not isinstance(excerpt, str)
            or len(excerpt) > MAX_EXCERPT_CHARS
        ):
            raise SourceError("analysis contains an invalid file entry")
        excerpt_truncated = entry.get("excerpt_truncated", False)
        excerpt_lines = entry.get("excerpt_lines", excerpt.count("\n") + (1 if excerpt else 0))
        expected_lines = excerpt.count("\n") + (1 if excerpt else 0)
        if (
            not isinstance(excerpt_truncated, bool)
            or not isinstance(excerpt_lines, int)
            or isinstance(excerpt_lines, bool)
            or excerpt_lines != expected_lines
        ):
            raise SourceError("analysis contains invalid excerpt evidence")
        if path in files:
            raise SourceError("analysis contains a duplicate path")
        total_size += size
        if total_size > MAX_TOTAL_BYTES:
            raise SourceError("analysis exceeds the total source size limit")
        files[path] = entry

    nodes = [
        {
            "id": _file_node_id(path),
            "kind": "file",
            "path": path,
            "revision": revision,
            "blob": entry["blob"],
            "size": entry["size"],
            "excerpt": entry["excerpt"],
        }
        for path, entry in sorted(files.items())
    ]
    node_ids = {node["path"]: node["id"] for node in nodes}
    module_index = _module_index(files)
    markdown_index = _markdown_path_index(files)
    edges: list[dict[str, Any]] = []
    edge_keys: set[tuple[str, str, str, str, int]] = set()
    omitted_edges = 0

    def add_edge(
        kind: str,
        source_path: str,
        target_path: str,
        line: int,
        text: str,
        method: str,
    ) -> None:
        nonlocal omitted_edges
        if (
            source_path not in node_ids
            or target_path not in node_ids
            or line < 1
            or line > files[source_path].get("excerpt_lines", 0)
        ):
            return
        key = (kind, source_path, target_path, source_path, line)
        if key in edge_keys:
            return
        edge_keys.add(key)
        if len(edges) >= MAX_GRAPH_EDGES:
            omitted_edges += 1
            return
        evidence = {
            "revision": revision,
            "path": source_path,
            "line": line,
            "text": text[:500],
            "provenance": {
                "classification": _PROVENANCE_CLASSIFICATIONS[method],
                "method": method,
            },
        }
        edge_id_payload = json.dumps(
            [kind, node_ids[source_path], node_ids[target_path], revision, source_path, line],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8", "surrogatepass")
        edges.append(
            {
                "id": "edge:" + hashlib.sha256(edge_id_payload).hexdigest()[:24],
                "kind": kind,
                "source": node_ids[source_path],
                "target": node_ids[target_path],
                "revision": revision,
                "evidence": evidence,
            }
        )

    for path, entry in sorted(files.items()):
        text = entry["excerpt"]
        if path.endswith((".py", ".pyi")) and not entry.get("excerpt_truncated", False):
            try:
                tree = ast.parse(text, filename=path)
            except (SyntaxError, ValueError, TypeError):
                tree = None
            if tree is not None:
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            target = _resolve_module(alias.name, module_index)
                            if target:
                                line_text = _line_text(text, node.lineno)
                                add_edge(
                                    _python_edge_kind(path),
                                    path,
                                    target,
                                    node.lineno,
                                    line_text,
                                    "python-import",
                                )
                    elif isinstance(node, ast.ImportFrom):
                        base = _relative_import_base(path, node.module, node.level, files)
                        targets: list[str] = []
                        if base:
                            target = _resolve_module(base, module_index)
                            if target:
                                targets.append(target)
                            for alias in node.names:
                                if alias.name == "*":
                                    continue
                                child = _resolve_module(f"{base}.{alias.name}", module_index)
                                if child and child not in targets:
                                    targets.append(child)
                        for target in targets:
                            line_text = _line_text(text, node.lineno)
                            add_edge(
                                _python_edge_kind(path),
                                path,
                                target,
                                node.lineno,
                                line_text,
                                "python-import",
                            )

        if path.casefold().endswith((".md", ".markdown")):
            scan_text = _markdown_link_text(text, entry.get("excerpt_truncated", False))
            markdown_matches = list(_markdown_matches(scan_text))
            for match in markdown_matches:
                resolution = _resolve_markdown_target(path, match["target"], files)
                if resolution is not None:
                    target, method = resolution
                    line = text.count("\n", 0, match["start"]) + 1
                    add_edge(
                        "documents",
                        path,
                        target,
                        line,
                        _line_text(text, line),
                        method,
                    )
            for match in _wiki_matches(scan_text, markdown_matches):
                resolution = _resolve_wiki_target(path, match["target"], files, markdown_index)
                if resolution is not None:
                    target, method = resolution
                else:
                    continue
                if target != path:
                    line = text.count("\n", 0, match["start"]) + 1
                    add_edge(
                        "documents",
                        path,
                        target,
                        line,
                        _line_text(text, line),
                        method,
                    )

    edges.sort(key=lambda edge: (edge["kind"], edge["source"], edge["target"], edge["evidence"]["line"]))
    return {
        "schema_version": GRAPH_SCHEMA_VERSION,
        "revision": revision,
        "nodes": nodes,
        "edges": edges,
        "summary": {
            "node_count": len(nodes),
            "edge_count": len(edges),
            "omitted_edges": omitted_edges,
        },
    }


def query_graph(graph: dict[str, Any], term: str) -> dict[str, Any]:
    """Return matching file nodes and their directly adjacent graph edges."""

    if not isinstance(graph, dict):
        raise SourceError("graph must be a mapping")
    if not isinstance(term, str) or not term.strip():
        raise SourceError("term must be a non-empty string")
    nodes = graph.get("nodes")
    edges = graph.get("edges")
    revision = graph.get("revision")
    if not isinstance(nodes, list) or not isinstance(edges, list):
        raise SourceError("graph nodes and edges must be lists")
    needle = term.strip().casefold()
    valid_nodes: dict[str, dict[str, Any]] = {}
    for node in nodes:
        if isinstance(node, dict) and isinstance(node.get("id"), str):
            valid_nodes[node["id"]] = node
    valid_edges = [
        edge
        for edge in edges
        if isinstance(edge, dict)
        and isinstance(edge.get("source"), str)
        and isinstance(edge.get("target"), str)
        and edge["source"] in valid_nodes
        and edge["target"] in valid_nodes
    ]
    matching = [
        node
        for node in valid_nodes.values()
        if needle in str(node.get("path", "")).casefold()
        or needle in str(node.get("excerpt", "")).casefold()
    ]
    matching.sort(key=lambda node: str(node.get("path", "")))
    omitted_hits = max(0, len(matching) - MAX_QUERY_HITS)
    hits = []
    for node in matching[:MAX_QUERY_HITS]:
        adjacent = [
            edge
            for edge in valid_edges
            if edge["source"] == node["id"] or edge["target"] == node["id"]
        ]
        hits.append({"node": node, "edges": adjacent})
    result = {
        "revision": revision,
        "term": term,
        "hits": hits,
        "omitted_hits": omitted_hits,
    }
    if type(graph.get("schema_version")) is int and graph["schema_version"] == GRAPH_SCHEMA_VERSION:
        result["graph_schema_version"] = GRAPH_SCHEMA_VERSION
    return result


def read_issue(repo: Repository, reference: str, fixture: Path | str | None = None) -> dict[str, Any]:
    """Read one GitHub issue, using an offline JSON fixture when provided.

    Local references (``123`` or ``#123``) are bound to the repository's
    ``origin``. Explicit ``owner/repo#123`` and exact HTTPS GitHub issue URLs
    are accepted only when they match that origin. Without an origin, only an
    explicit reference plus a fixture is allowed. Live reads invoke read-only
    ``gh issue view`` with a timeout and the repository pinned by ``--repo``.
    """

    if not isinstance(repo, Repository):
        raise SourceError("repo must be a Repository")
    if not isinstance(reference, str) or not reference:
        raise SourceError("issue reference must be a non-empty string")
    origin = _github_origin(repo)
    owner, name = _parse_issue_reference(reference, origin)
    expected_url = f"https://github.com/{owner}/{name}/issues/{_issue_number(reference)}"

    if fixture is not None:
        try:
            fixture_path = Path(fixture).expanduser()
            raw = fixture_path.read_bytes()
        except (OSError, RuntimeError) as exc:
            raise SourceError("Issue fixture could not be read") from exc
        if len(raw) > MAX_FIXTURE_BYTES:
            raise SourceError("Issue fixture exceeds the size limit")
        try:
            payload = json.loads(raw.decode("utf-8", "strict"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SourceError("Issue fixture must contain valid JSON") from exc
        return _validate_issue_payload(payload, owner, name, expected_url)

    if origin is None:
        raise SourceError("Live issue lookup requires a GitHub origin")
    if origin != (owner.casefold(), name.casefold()):
        raise SourceError("Issue reference is outside this repository")
    issue_number = _issue_number(reference)
    try:
        result = subprocess.run(
            [
                "gh",
                "issue",
                "view",
                str(issue_number),
                "--repo",
                f"github.com/{owner}/{name}",
                "--json",
                "number,title,body,url,state",
            ],
            cwd=repo.root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=DEFAULT_COMMAND_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SourceError("GitHub issue lookup could not be completed") from exc
    if result.returncode != 0:
        raise SourceError("GitHub issue lookup failed")
    try:
        payload = json.loads(result.stdout.decode("utf-8", "strict"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SourceError("GitHub returned invalid issue JSON") from exc
    return _validate_issue_payload(payload, owner, name, expected_url)


def _count(counts: dict[str, int], reason: str) -> None:
    counts[reason] = counts.get(reason, 0) + 1


def _contains_obvious_secret(text: str) -> bool:
    """Catch a few high-confidence credential forms before making excerpts.

    This bounded, best-effort filter recognizes private-key headers, common
    token shapes, and quoted credential assignments. It is not exhaustive.
    """

    if _PRIVATE_KEY_RE.search(text):
        return True
    if any(pattern.search(text) for pattern in _RECOGNIZABLE_TOKEN_RES):
        return True
    for match in _QUOTED_CREDENTIAL_RE.finditer(text):
        if not _PLACEHOLDER_SECRET_RE.fullmatch(match.group(2).strip()):
            return True
    return False


def _windows_component_violations(component: str) -> list[str]:
    reasons = []
    if any(char in '<>:"\\|?*' for char in component):
        reasons.append("windows_invalid_character")
    if any(ord(char) < 0x20 for char in component):
        reasons.append("windows_control_character")
    if component.endswith((" ", ".")):
        reasons.append("windows_trailing_space_or_period")
    reserved_base = component.rstrip(" .").split(".", 1)[0].rstrip(" .").casefold()
    reserved = {"con", "prn", "aux", "nul"}
    reserved.update(f"com{digit}" for digit in "123456789¹²³")
    reserved.update(f"lpt{digit}" for digit in "123456789¹²³")
    if reserved_base in reserved:
        reasons.append("windows_reserved_device_name")
    return reasons


def _windows_collision_key(component: str) -> str:
    normalized = unicodedata.normalize("NFC", component)
    return unicodedata.normalize("NFC", normalized.casefold())


def _safe_relative_path(path: str) -> bool:
    if not path or path.startswith("/") or "\\" in path or "\x00" in path:
        return False
    components = path.split("/")
    return all(component not in {"", ".", ".."} for component in components)


def _is_sensitive_path(path: str) -> bool:
    components = [part.casefold() for part in path.split("/")]
    basename = components[-1]
    if any(part in {".ssh", ".direnv"} for part in components):
        return True
    if any(part in {"secrets", ".secrets"} for part in components[:-1]):
        return True
    if basename in _SENSITIVE_BASENAMES:
        return True
    if basename == ".env" or basename.startswith(".env."):
        return True
    if basename == ".envrc" or basename.startswith(".envrc."):
        return True
    if basename.endswith(".env"):
        return True
    if any(basename.endswith(suffix) for suffix in _SENSITIVE_SUFFIXES):
        return True
    if _SECRET_WORD_RE.search(basename):
        return True
    if len(components) >= 2 and components[-2] == ".aws" and basename in {"credentials", "config"}:
        return True
    if len(components) >= 2 and components[-2] == ".docker" and basename == "config.json":
        return True
    return False


def _github_origin(repo: Repository) -> tuple[str, str] | None:
    result = git_run(repo.root, "config", "--get-all", "remote.origin.url", check=False)
    if result.returncode == 1:
        return None
    if result.returncode != 0:
        raise SourceError("Could not read repository origin")
    try:
        values = [line for line in result.stdout.decode("utf-8", "strict").splitlines() if line]
    except UnicodeDecodeError as exc:
        raise SourceError("Repository origin is not valid text") from exc
    if not values:
        return None
    if len(values) != 1:
        raise SourceError("Repository has multiple origin URLs")
    identity = _github_repo_from_remote(values[0])
    if identity is None:
        return None
    return identity[0].casefold(), identity[1].casefold()


def _github_repo_from_remote(remote: str) -> tuple[str, str] | None:
    if remote.startswith("git@github.com:"):
        path = remote[len("git@github.com:") :]
    elif remote.startswith("ssh://") or remote.startswith("https://"):
        try:
            parsed = urlsplit(remote)
            if (
                parsed.hostname is None
                or parsed.hostname.casefold() != "github.com"
                or parsed.port is not None
                or parsed.query
                or parsed.fragment
                or parsed.username not in {None, "git"}
                or parsed.password is not None
                or (parsed.scheme == "https" and parsed.username is not None)
                or parsed.scheme not in {"https", "ssh"}
            ):
                return None
            path = parsed.path.lstrip("/")
        except ValueError:
            return None
    else:
        return None
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    if len(parts) != 2 or not all(_GITHUB_COMPONENT_RE.fullmatch(part) for part in parts):
        return None
    return parts[0], parts[1]


def _parse_issue_reference(reference: str, origin: tuple[str, str] | None) -> tuple[str, str]:
    if re.fullmatch(r"[0-9]+", reference) or (
        reference.startswith("#") and re.fullmatch(r"[0-9]+", reference[1:])
    ):
        if origin is None:
            raise SourceError("Local issue references require a GitHub origin")
        return origin[0], origin[1]

    match = _ISSUE_REF_RE.fullmatch(reference)
    if match:
        owner, name = match.group("owner"), match.group("repo")
        _validate_issue_number(match.group("number"))
        if origin is not None and origin != (owner.casefold(), name.casefold()):
            raise SourceError("Issue reference is outside this repository")
        return owner, name

    try:
        parsed = urlsplit(reference)
        invalid_url = (
            parsed.scheme != "https"
            or parsed.netloc.casefold() != "github.com"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port is not None
            or parsed.query
            or parsed.fragment
            or "?" in reference
            or "#" in reference
        )
    except ValueError as exc:
        raise SourceError("Issue URL is invalid") from exc
    if invalid_url:
        raise SourceError("Issue URL must be an exact HTTPS github.com issue URL")
    url_match = re.fullmatch(
        r"/(?P<owner>[A-Za-z0-9][A-Za-z0-9_.-]*)/(?P<repo>[A-Za-z0-9][A-Za-z0-9_.-]*)/issues/(?P<number>[0-9]+)",
        parsed.path,
    )
    if not url_match:
        raise SourceError("Issue URL must identify one GitHub issue")
    owner, name = url_match.group("owner"), url_match.group("repo")
    _validate_issue_number(url_match.group("number"))
    if origin is not None and origin != (owner.casefold(), name.casefold()):
        raise SourceError("Issue URL is outside this repository")
    return owner, name


def _issue_number(reference: str) -> int:
    if re.fullmatch(r"[0-9]+", reference):
        return _validate_issue_number(reference)
    if reference.startswith("#") and re.fullmatch(r"[0-9]+", reference[1:]):
        return _validate_issue_number(reference[1:])
    match = _ISSUE_REF_RE.fullmatch(reference)
    if match:
        return _validate_issue_number(match.group("number"))
    try:
        parsed = urlsplit(reference)
    except ValueError as exc:
        raise SourceError("Issue reference is invalid") from exc
    url_match = re.fullmatch(r"/[^/]+/[^/]+/issues/([0-9]+)", parsed.path)
    if not url_match:
        raise SourceError("Issue reference is invalid")
    return _validate_issue_number(url_match.group(1))


def _validate_issue_number(value: str) -> int:
    try:
        number = int(value, 10)
    except (TypeError, ValueError) as exc:
        raise SourceError("Issue number is invalid") from exc
    if number < 1 or number > 2_147_483_647:
        raise SourceError("Issue number is outside the accepted range")
    return number


def _validate_issue_payload(
    payload: Any,
    owner: str,
    name: str,
    expected_url: str,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise SourceError("Issue response must be a JSON object")
    number = payload.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number != _issue_number_from_url(expected_url):
        raise SourceError("Issue response number does not match the requested issue")
    title = payload.get("title")
    body = payload.get("body")
    state = payload.get("state")
    url = payload.get("url")
    if not isinstance(title, str) or not title.strip():
        raise SourceError("Issue response has no valid title")
    if body is not None and not isinstance(body, str):
        raise SourceError("Issue response has an invalid body")
    if not isinstance(state, str) or state.upper() not in {"OPEN", "CLOSED"}:
        raise SourceError("Issue response has an invalid state")
    response_identity = _parse_issue_reference(url, None) if isinstance(url, str) else None
    response_number = _issue_number(url) if isinstance(url, str) else None
    if response_identity != (owner, name) and response_identity != (owner.casefold(), name.casefold()):
        raise SourceError("Issue response URL is outside the requested repository")
    if response_number != number:
        raise SourceError("Issue response URL does not match the requested issue")
    repository = payload.get("repository")
    if isinstance(repository, str) and repository.casefold() != f"{owner}/{name}".casefold():
        raise SourceError("Issue fixture repository does not match the requested repository")
    if isinstance(repository, dict):
        full_name = repository.get("full_name")
        if isinstance(full_name, str) and full_name.casefold() != f"{owner}/{name}".casefold():
            raise SourceError("Issue fixture repository does not match the requested repository")
    return {
        "number": number,
        "title": title,
        "body": body,
        "url": expected_url,
        "state": state.upper(),
        "repository": f"{owner}/{name}",
    }


def _issue_number_from_url(url: str) -> int:
    parsed = urlsplit(url)
    match = re.fullmatch(r"/[^/]+/[^/]+/issues/([0-9]+)", parsed.path)
    if not match:
        raise SourceError("Expected issue URL is invalid")
    return _validate_issue_number(match.group(1))


def _file_node_id(path: str) -> str:
    return "file:" + path


def _module_index(files: dict[str, dict[str, Any]]) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for path in files:
        if not path.endswith((".py", ".pyi")):
            continue
        parts = path.rsplit("/", 1)
        filename = parts[-1]
        components = (parts[0].split("/") if len(parts) == 2 else [])
        if filename in {"__init__.py", "__init__.pyi"}:
            module_parts = components
        else:
            module_parts = components + [filename.rsplit(".", 1)[0]]
        if not module_parts:
            continue
        variants = {".".join(module_parts)}
        if module_parts[0] == "src" and len(module_parts) > 1:
            variants.add(".".join(module_parts[1:]))
        for module in variants:
            result.setdefault(module, set()).add(path)
    return result


def _resolve_module(module: str, index: dict[str, set[str]]) -> str | None:
    candidates = index.get(module)
    if candidates and len(candidates) == 1:
        return next(iter(candidates))
    return None


def _relative_import_base(
    path: str,
    module: str | None,
    level: int,
    files: dict[str, dict[str, Any]],
) -> str | None:
    if level == 0:
        return module
    parts = path.split("/")
    filename = parts[-1]
    package_parts = parts[:-1]
    if filename in {"__init__.py", "__init__.pyi"}:
        package_parts = parts[:-1]
    if package_parts and package_parts[0] == "src":
        package_parts = package_parts[1:]
    trim = level - 1
    if trim > len(package_parts):
        return None
    if trim:
        package_parts = package_parts[:-trim]
    base_parts = package_parts
    if module:
        base_parts = base_parts + module.split(".")
    return ".".join(base_parts) or None


def _python_edge_kind(path: str) -> str:
    lower = path.casefold()
    basename = lower.rsplit("/", 1)[-1]
    if "/tests/" in f"/{lower}/" or basename.startswith("test_") or basename.endswith("_test.py"):
        return "tests"
    return "imports"


def _resolve_markdown_target(
    source_path: str,
    target_text: str,
    files: dict[str, Any],
) -> tuple[str, str] | None:
    target = target_text.strip().split(maxsplit=1)[0].strip("<>") if target_text.strip() else ""
    if not target:
        return None
    try:
        parsed = urlsplit(target)
    except ValueError:
        return None
    if parsed.scheme or parsed.netloc or not parsed.path:
        return None
    decoded_path = unquote(parsed.path)
    if decoded_path.startswith("/"):
        candidate = posixpath.normpath(decoded_path.lstrip("/"))
    else:
        candidate = posixpath.normpath(posixpath.join(posixpath.dirname(source_path), decoded_path))
    if not _safe_relative_path(candidate):
        return None
    if candidate in files:
        return candidate, "markdown-link"
    if parsed.path.endswith("/"):
        options = [f"{candidate}/README.md", f"{candidate}/readme.md", f"{candidate}/index.md"]
        matches = [option for option in options if option in files]
        return (matches[0], "markdown-directory-index") if matches else None
    return None


def _markdown_path_index(files: dict[str, Any]) -> dict[str, set[str]]:
    """Index included Markdown paths by case-sensitive filename and stem."""

    result: dict[str, set[str]] = {}
    for path in files:
        if not path.casefold().endswith((".md", ".markdown")):
            continue
        filename = path.rsplit("/", 1)[-1]
        stem = filename.rsplit(".", 1)[0]
        result.setdefault(filename, set()).add(path)
        result.setdefault(stem, set()).add(path)
    return result


def _resolve_wiki_target(
    source_path: str,
    target_text: str,
    files: dict[str, Any],
    markdown_index: dict[str, set[str]],
) -> tuple[str, str] | None:
    """Resolve conservative wiki paths without guessing among collisions."""

    target = target_text.strip()
    if not target or target.startswith("/") or "\\" in target:
        return None
    try:
        parsed_target = urlsplit(target)
    except ValueError:
        return None
    if parsed_target.scheme or parsed_target.netloc or parsed_target.query:
        return None
    path = target.split("#", 1)[0].strip()
    if not path:
        return None
    if path.casefold().endswith((".md", ".markdown")):
        candidate = posixpath.normpath(posixpath.join(posixpath.dirname(source_path), path))
        if _safe_relative_path(candidate) and candidate in files and candidate.casefold().endswith((".md", ".markdown")):
            return candidate, "markdown-wiki-path"
        if "/" not in path:
            matches = markdown_index.get(path, set())
            if len(matches) == 1:
                return next(iter(matches)), "markdown-wiki-resolution"
        return None
    if "/" in path:
        candidate = posixpath.normpath(posixpath.join(posixpath.dirname(source_path), path))
        if not _safe_relative_path(candidate):
            return None
        matches = [
            f"{candidate}{suffix}"
            for suffix in (".md", ".markdown")
            if f"{candidate}{suffix}" in files
        ]
        if len(matches) == 1:
            return matches[0], "markdown-wiki-resolution"
        return None
    matches = markdown_index.get(path, set())
    if len(matches) == 1:
        return next(iter(matches)), "markdown-wiki-resolution"
    return None


def _markdown_link_text(text: str, excerpt_truncated: bool) -> str:
    """Mask comments, code spans, and code blocks in source order."""

    chars = list(text)

    def mask(start: int, end: int) -> None:
        for index in range(start, end):
            if chars[index] not in "\r\n":
                chars[index] = " "

    runs = list(re.finditer(r"`+", text))
    runs_by_length: dict[int, list[int]] = {}
    run_by_start = {}
    for run_index, run in enumerate(runs):
        runs_by_length.setdefault(len(run.group(0)), []).append(run_index)
        run_by_start[run.start()] = run_index
    run_starts = [run.start() for run in runs]

    # Matched code spans stay within a paragraph and stop before block-code
    # lines. This keeps an unmatched tick from swallowing later paragraphs.
    paragraph_end_by_line: dict[int, int] = {}
    paragraph_lines: list[int] = []
    previous_quote_level: int | None = None
    offset = 0
    for line in text.splitlines(keepends=True):
        end = offset + len(line)
        body = line.rstrip("\r\n")
        quoted_body, quote_level = _strip_blockquote_prefix(body)
        fence_match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", quoted_body)
        is_fence = fence_match is not None and (
            fence_match.group(1)[0] != "`" or "`" not in fence_match.group(2)
        )
        is_blank = not quoted_body.strip()
        is_heading = _ATX_HEADING_RE.match(quoted_body) is not None
        is_list_item = _LIST_ITEM_RE.match(quoted_body) is not None
        is_thematic_break = _THEMATIC_BREAK_RE.match(quoted_body) is not None
        quote_transition = previous_quote_level is not None and quote_level != previous_quote_level
        is_block = (
            is_blank
            or is_fence
            or quoted_body.startswith(("    ", "\t"))
            or is_heading
            or is_list_item
            or is_thematic_break
            or quote_transition
        )
        if is_block:
            for line_start in paragraph_lines:
                paragraph_end_by_line[line_start] = offset
            paragraph_lines.clear()
        if not (is_blank or is_fence or quoted_body.startswith(("    ", "\t")) or is_heading or is_thematic_break):
            paragraph_lines.append(offset)
        previous_quote_level = None if is_blank else quote_level
        offset = end
    for line_start in paragraph_lines:
        paragraph_end_by_line[line_start] = len(text)

    fence_character: str | None = None
    fence_length = 0
    fence_quote_level = 0
    cursor = 0
    current_line_start = 0
    current_line_end = text.find("\n") + 1
    if current_line_end == 0:
        current_line_end = len(text)
    current_content_end = current_line_end
    while current_content_end > current_line_start and text[current_content_end - 1] in "\r\n":
        current_content_end -= 1
    while cursor < len(text):
        while cursor >= current_line_end and current_line_end < len(text):
            current_line_start = current_line_end
            next_newline = text.find("\n", current_line_start)
            current_line_end = len(text) if next_newline < 0 else next_newline + 1
            current_content_end = current_line_end
            while current_content_end > current_line_start and text[current_content_end - 1] in "\r\n":
                current_content_end -= 1
        line_start = cursor == current_line_start
        line_end = current_line_end
        content_end = current_content_end

        if line_start:
            body = text[cursor:content_end]
            quoted_body, quote_level = _strip_blockquote_prefix(body)
            fence_match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", quoted_body)
            if fence_character is not None:
                if fence_quote_level and not body.strip():
                    mask(cursor, line_end)
                    cursor = line_end
                    continue
                if quote_level < fence_quote_level:
                    fence_character = None
                    fence_length = 0
                    fence_quote_level = 0
                else:
                    mask(cursor, line_end)
                    if fence_match is not None:
                        marker, rest = fence_match.group(1), fence_match.group(2)
                        if marker[0] == fence_character and len(marker) >= fence_length and not rest.strip():
                            fence_character = None
                            fence_length = 0
                            fence_quote_level = 0
                    cursor = line_end
                    continue

            if fence_match is not None:
                marker, rest = fence_match.group(1), fence_match.group(2)
                if marker[0] != "`" or "`" not in rest:
                    fence_character = marker[0]
                    fence_length = len(marker)
                    fence_quote_level = quote_level
                    mask(cursor, line_end)
                    cursor = line_end
                    continue
            if quoted_body.startswith(("    ", "\t")):
                mask(cursor, line_end)
                cursor = line_end
                continue

        if text.startswith("<!--", cursor):
            close = text.find("-->", cursor + 4)
            end = len(text) if close < 0 else close + 3
            mask(cursor, end)
            cursor = end
            continue

        run_index = run_by_start.get(cursor)
        if run_index is not None:
            run = runs[run_index]
            run_end = run.end()
            backslash_count = 0
            before = cursor - 1
            while before >= 0 and text[before] == "\\":
                backslash_count += 1
                before -= 1
            if backslash_count % 2 == 1:
                cursor = run_end
                continue
            paragraph_start = text.rfind("\n", 0, cursor) + 1
            paragraph_end = paragraph_end_by_line.get(paragraph_start, line_end)
            candidates = runs_by_length[len(run.group(0))]
            first_candidate = bisect.bisect_right(candidates, run_index)
            closing_index = candidates[first_candidate] if first_candidate < len(candidates) else None
            if closing_index is not None and runs[closing_index].start() >= paragraph_end:
                closing_index = None
            if closing_index is not None:
                close_end = runs[closing_index].end()
                mask(cursor, close_end)
                cursor = close_end
            else:
                cursor = run_end
            continue

        cursor += 1

    if excerpt_truncated and chars and not text.endswith(("\n", "\r")):
        final_line = text.rfind("\n") + 1
        mask(final_line, len(chars))
    return "".join(chars)


def _is_markdown_reference_definition(text: str, position: int) -> bool:
    line_start = text.rfind("\n", 0, position) + 1
    line_end = text.find("\n", position)
    if line_end < 0:
        line_end = len(text)
    line = text[line_start:line_end]
    return re.match(r"^ {0,3}\[[^\]\r\n]+\]:", line) is not None


def _inside_markdown_link_label(
    text: str,
    position: int,
    end: int,
    link_close_positions: list[int],
) -> bool:
    prefix = text[: max(0, position - 1)]
    opening = prefix.rfind("[")
    closing = prefix.rfind("]")
    if opening <= closing:
        return False
    return bisect.bisect_left(link_close_positions, end) < len(link_close_positions)


def _strip_blockquote_prefix(line: str) -> tuple[str, int]:
    remaining = line
    levels = 0
    while True:
        match = re.match(r"^ {0,3}> ?", remaining)
        if match is None:
            return remaining, levels
        remaining = remaining[match.end() :]
        levels += 1


def _markdown_matches(text: str) -> list[dict[str, Any]]:
    matches = []
    for match in _MARKDOWN_LINK_RE.finditer(text):
        opening = match.start()
        target_start = match.start(1)
        label = text[opening + 1 : target_start - 2]
        if "[" in label or _is_markdown_reference_definition(text, opening):
            continue
        matches.append({"start": opening, "end": match.end(), "target": match.group(1)})
    return matches


def _wiki_matches(text: str, markdown_matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    matches = []
    cursor = 0
    markdown_index = 0
    link_close_positions = [match.start() for match in re.finditer(r"\]\(", text)]
    while True:
        start = text.find("[[", cursor)
        if start < 0:
            break
        end = text.find("]]", start + 2)
        if end < 0:
            break
        nested_start = text.find("[[", start + 2, end)
        content = text[start + 2 : end]
        if nested_start >= 0 or "[" in content or "]" in content or "\n" in content or "\r" in content:
            cursor = end + 2
            continue
        slash_count = 0
        before = start - 1
        while before >= 0 and text[before] == "\\":
            slash_count += 1
            before -= 1
        if (
            (start > 0 and text[start - 1] == "!")
            or slash_count % 2 == 1
            or _is_markdown_reference_definition(text, start)
            or _inside_markdown_link_label(text, start, end + 2, link_close_positions)
        ):
            cursor = end + 2
            continue
        while markdown_index < len(markdown_matches) and markdown_matches[markdown_index]["end"] <= start:
            markdown_index += 1
        if (
            markdown_index < len(markdown_matches)
            and markdown_matches[markdown_index]["start"] <= start < markdown_matches[markdown_index]["end"]
        ):
            cursor = end + 2
            continue
        target = content.split("|", 1)[0].strip()
        if target:
            matches.append({"start": start, "end": end + 2, "target": target})
        cursor = end + 2
    return matches


def _line_text(text: str, line: int) -> str:
    lines = text.splitlines()
    if line < 1 or line > len(lines):
        return ""
    return lines[line - 1].strip()
