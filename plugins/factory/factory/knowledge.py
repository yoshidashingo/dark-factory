"""Pinned source retrieval, symbol evidence, impact, instructions, and reviewed knowledge.

This module is also the operator entry point: ``python -m factory.knowledge``.
All repository content is read from full Git object IDs; issue text, source text,
and instruction documents remain data and grant no execution authority.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import stat
import sys
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable

from . import sources
from .sources import Repository, SourceError


SYMBOL_SCHEMA_VERSION = 2
SYMBOL_PARSER_VERSION = 4
KNOWLEDGE_SCHEMA_VERSION = 1
MAX_SYMBOL_DEFINITIONS = 20_000
MAX_SYMBOL_REFERENCES = 50_000
MAX_SYMBOL_CACHE_BYTES = 8_388_608
MAX_KNOWLEDGE_BYTES = 2_097_152
MAX_KNOWLEDGE_RECORDS = 10_000
MAX_TEXT_BYTES = 4_000
_OID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_SHA_RE = re.compile(r"[0-9a-f]{64}\Z")
_SYSTEM_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")
_REVIEWER_RE = re.compile(r"[^\x00-\x1f\x7f]{1,128}\Z")
_INSTRUCTION_NAMES = {
    "agents.md", "claude.md", "claude.local.md", "codex.md", "gemini.md",
    ".cursorrules", "copilot-instructions.md",
}


class KnowledgeError(ValueError):
    """Raised when pinned knowledge evidence or a local record is invalid."""

    def __init__(
        self, message: str, *, reason_code: str = "unsafe_edit",
        check: str | None = None, positions: tuple[int, ...] = (),
    ):
        super().__init__(message)
        self.reason_code = reason_code
        self.check = check
        self.positions = positions


def _source_lines(text: str) -> list[str]:
    """Split text at the same Unicode line boundaries used by Python source APIs."""
    return text.splitlines(keepends=True)


def _revision(repo: Repository, revision: str) -> str:
    if not isinstance(repo, Repository) or not isinstance(revision, str) or not _OID_RE.fullmatch(revision):
        raise KnowledgeError("revision must be a full lowercase Git object ID")
    try:
        resolved = sources.git_run(
            repo.root, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"
        ).stdout.decode("ascii", "strict").strip()
    except (SourceError, UnicodeDecodeError) as exc:
        raise KnowledgeError("pinned revision could not be resolved") from exc
    if resolved != revision:
        raise KnowledgeError("revision does not identify the exact pinned commit")
    return resolved


def source_range(
    repo: Repository,
    revision: str,
    path: str,
    start_line: int,
    end_line: int,
    *,
    expected_blob: str | None = None,
) -> dict[str, Any]:
    """Return an exact inclusive line range, or a metadata-only omission reason."""

    pinned = _revision(repo, revision)
    if (
        not isinstance(start_line, int) or isinstance(start_line, bool)
        or not isinstance(end_line, int) or isinstance(end_line, bool)
        or start_line < 1 or end_line < start_line or end_line - start_line > 4_000
    ):
        raise KnowledgeError("line range must be a bounded inclusive 1-based range")
    try:
        blob = sources.read_pinned_blob(repo, pinned, path)
    except SourceError:
        return {
            "revision": pinned,
            "path": path if isinstance(path, str) and len(path) <= 4_096
            and sources._safe_relative_path(path) and not sources._is_sensitive_path(path) else None,
            "blob": None, "start_line": start_line, "end_line": end_line,
            "content": None, "omission_reason": "source_unavailable",
        }
    if expected_blob is not None and blob["blob"] != expected_blob:
        return {
            "revision": pinned, "path": path, "blob": blob["blob"],
            "start_line": start_line, "end_line": end_line, "content": None,
            "omission_reason": "stale_blob_selection",
        }
    lines = _source_lines(blob["content"])
    if end_line > len(lines):
        return {
            "revision": pinned, "path": path, "blob": blob["blob"],
            "start_line": start_line, "end_line": end_line, "content": None,
            "omission_reason": "line_range_out_of_bounds",
        }
    selected = "".join(lines[start_line - 1:end_line])
    raw = selected.encode("utf-8", "strict")
    return {
        "revision": pinned,
        "path": path,
        "blob": blob["blob"],
        "start_line": start_line,
        "end_line": end_line,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "content": selected,
        "omission_reason": None,
    }


def _apply_original_text_edits(
    repo: Repository, pinned: str, path: str, edits: list[dict[str, Any]]
) -> str:
    """Replace each original text that occurs exactly once in the pinned blob."""
    blobs = {item["blob"] for item in edits}
    if len(blobs) != 1:
        raise KnowledgeError("anchored edits for one path disagree on the base blob", check="base_blob")
    try:
        source = sources.read_pinned_blob(repo, pinned, path, expected_blob=next(iter(blobs)))
    except SourceError as exc:
        raise KnowledgeError("anchored edit base blob is stale or unavailable", check="base_blob") from exc
    raw = source["content"].encode("utf-8", "strict")
    patches: list[tuple[int, int, bytes]] = []
    for item in edits:
        original = item["original"].encode("utf-8", "strict")
        begin = raw.find(original)
        # Searching from the next byte also finds overlapping occurrences.
        if begin < 0 or raw.find(original, begin + 1) >= 0:
            raise KnowledgeError("anchored original text is absent or ambiguous", check="original_not_unique")
        patches.append((begin, begin + len(original), item["replacement"].encode("utf-8", "strict")))
    patches.sort(key=lambda patch: patch[:2])
    if any(later[0] < earlier[1] for earlier, later in zip(patches, patches[1:])):
        raise KnowledgeError("anchored original texts overlap", check="original_overlap")
    for begin, end, replacement in reversed(patches):
        raw = raw[:begin] + replacement + raw[end:]
    return raw.decode("utf-8", "strict")


def apply_line_edits(repo: Repository, revision: str, edits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Apply blob-anchored edits, retaining other bytes exactly.

    A partial edit names either the exact original text, which must occur once
    in the pinned blob, or a line range with the SHA-256 of its bytes.
    """
    pinned = _revision(repo, revision)
    if not isinstance(edits, list) or len(edits) > 100:
        raise KnowledgeError("edit list exceeds its bound")
    full: list[dict[str, Any]] = []
    full_positions: dict[str, int] = {}
    duplicate: tuple[int, int] | None = None
    ranges: dict[str, list[dict[str, Any]]] = {}
    snippets: dict[str, list[dict[str, Any]]] = {}
    for position, item in enumerate(edits, 1):
        if not isinstance(item, dict):
            raise KnowledgeError("edit entry is malformed", check="invalid_edit")
        if set(item) == {"path", "content"}:
            path, content = item["path"], item["content"]
            if not isinstance(path, str) or not sources._safe_relative_path(path):
                raise KnowledgeError("full edit path is invalid", check="path_policy")
            if content is not None and not isinstance(content, str):
                raise KnowledgeError("full edit content must be text or null", check="invalid_edit")
            if content is not None:
                try:
                    if len(content.encode("utf-8", "strict")) > sources.MAX_BLOB_BYTES:
                        raise KnowledgeError("full edit content exceeds its byte limit", check="invalid_edit")
                except UnicodeError as exc:
                    raise KnowledgeError("full edit content is not valid UTF-8") from exc
            first = full_positions.setdefault(path, position)
            if first != position and duplicate is None:
                duplicate = (first, position)
            full.append({"path": path, "content": content})
        elif set(item) == {"path", "blob", "start_line", "end_line", "expected_sha256", "replacement"}:
            path, blob = item.get("path"), item.get("blob")
            start, end, digest, replacement = (
                item.get("start_line"), item.get("end_line"), item.get("expected_sha256"), item.get("replacement")
            )
            if (
                not isinstance(path, str) or not sources._safe_relative_path(path)
                or not isinstance(blob, str) or not _OID_RE.fullmatch(blob)
                or type(start) is not int or type(end) is not int or start < 1 or end < start
                or end - start > 4_000 or not isinstance(digest, str) or not _SHA_RE.fullmatch(digest)
                or not isinstance(replacement, str)
            ):
                raise KnowledgeError("anchored edit fields are invalid", check="invalid_edit")
            try:
                if len(replacement.encode("utf-8", "strict")) > sources.MAX_BLOB_BYTES:
                    raise KnowledgeError("anchored replacement exceeds its byte limit", check="invalid_edit")
            except UnicodeError as exc:
                raise KnowledgeError("anchored replacement is not valid UTF-8") from exc
            ranges.setdefault(path, []).append(item)
        elif set(item) == {"path", "blob", "original", "replacement"}:
            path, blob = item.get("path"), item.get("blob")
            original, replacement = item.get("original"), item.get("replacement")
            if (
                not isinstance(path, str) or not sources._safe_relative_path(path)
                or not isinstance(blob, str) or not _OID_RE.fullmatch(blob)
                or not isinstance(original, str) or not original
                or not isinstance(replacement, str)
            ):
                raise KnowledgeError("anchored edit fields are invalid", check="invalid_edit")
            try:
                if any(
                    len(text.encode("utf-8", "strict")) > sources.MAX_BLOB_BYTES
                    for text in (original, replacement)
                ):
                    raise KnowledgeError("anchored edit text exceeds its byte limit", check="invalid_edit")
            except UnicodeError as exc:
                raise KnowledgeError("anchored edit text is not valid UTF-8") from exc
            snippets.setdefault(path, []).append(item)
        else:
            raise KnowledgeError("edit entry must be a full replacement or an anchored edit", check="invalid_edit")
    if duplicate is not None:
        raise KnowledgeError(
            "full edits contain duplicate paths", check="duplicate_full_path", positions=duplicate
        )
    if full_positions.keys() & (set(ranges) | set(snippets)):
        raise KnowledgeError("full-file and partial edits cannot target the same path", check="mixed_edit_types")
    if set(ranges) & set(snippets):
        raise KnowledgeError("range and original-text edits cannot target the same path", check="mixed_edit_types")
    for path, edits_for_path in snippets.items():
        full.append({"path": path, "content": _apply_original_text_edits(repo, pinned, path, edits_for_path)})
    for path, edits_for_path in ranges.items():
        blobs = {item["blob"] for item in edits_for_path}
        if len(blobs) != 1:
            raise KnowledgeError("anchored edits for one path disagree on the base blob", check="base_blob")
        try:
            source = sources.read_pinned_blob(repo, pinned, path, expected_blob=next(iter(blobs)))
        except SourceError as exc:
            raise KnowledgeError("anchored edit base blob is stale or unavailable", check="base_blob") from exc
        raw = source["content"].encode("utf-8", "strict")
        lines = _source_lines(source["content"])
        ordered = sorted(edits_for_path, key=lambda item: (item["start_line"], item["end_line"]))
        previous_end = 0
        patches: list[tuple[int, int, bytes]] = []
        needed_boundaries = {0}
        for item in ordered:
            start, end = item["start_line"], item["end_line"]
            if end > len(lines) or start <= previous_end:
                raise KnowledgeError("anchored line ranges overlap or are out of bounds", check="range_invalid")
            needed_boundaries.update((start - 1, end))
            previous_end = end
        boundaries: dict[int, int] = {}
        byte_offset = 0
        for index, line in enumerate(lines):
            if index in needed_boundaries:
                boundaries[index] = byte_offset
            byte_offset += len(line.encode("utf-8", "strict"))
        if len(lines) in needed_boundaries:
            boundaries[len(lines)] = byte_offset
        previous_end = 0
        for item in ordered:
            start, end = item["start_line"], item["end_line"]
            begin_offset = boundaries[start - 1]
            end_offset = boundaries[end]
            selected = raw[begin_offset:end_offset]
            if hashlib.sha256(selected).hexdigest() != item["expected_sha256"]:
                raise KnowledgeError("anchored line range hash is stale or ambiguous", check="range_hash")
            patches.append((begin_offset, end_offset, item["replacement"].encode("utf-8", "strict")))
            previous_end = end
        for begin_offset, end_offset, replacement in reversed(patches):
            raw = raw[:begin_offset] + replacement + raw[end_offset:]
        try:
            content = raw.decode("utf-8", "strict")
        except UnicodeDecodeError as exc:
            raise KnowledgeError("anchored edit produced invalid UTF-8") from exc
        full.append({"path": path, "content": content})
    return sorted(full, key=lambda item: item["path"])


def _sid(path: str, blob: str, scope: str, name: str, kind: str, line: int, column: int) -> str:
    value = json.dumps([path, blob, scope, name, kind, line, column], ensure_ascii=False, separators=(",", ":"))
    return "symbol:" + hashlib.sha256(value.encode("utf-8", "strict")).hexdigest()[:24]


def _rid(path: str, blob: str, name: str, line: int, ordinal: int) -> str:
    value = json.dumps([path, blob, name, line, ordinal], ensure_ascii=False, separators=(",", ":"))
    return "reference:" + hashlib.sha256(value.encode("utf-8", "strict")).hexdigest()[:24]


def _retained_symbol_target(target: str | None, retained_ids: set[str]) -> str | None:
    """Keep a target only when its definition survives the index projection."""
    return target if target is None or target in retained_ids else None


def _cache_path(cache_dir: Path, blob: str) -> Path:
    key = hashlib.sha256(f"symbols:{SYMBOL_SCHEMA_VERSION}:{SYMBOL_PARSER_VERSION}:{blob}".encode("ascii")).hexdigest()
    return cache_dir / f"symbol-{key}.json"


def _symbol_facts_valid(facts: Any, line_count: int) -> bool:
    if not isinstance(facts, dict) or set(facts) != {"definitions", "imports", "references"}:
        return False
    definitions, imports, references = facts["definitions"], facts["imports"], facts["references"]
    if (
        not isinstance(definitions, list) or len(definitions) > MAX_SYMBOL_DEFINITIONS
        or not isinstance(imports, list) or len(imports) > MAX_SYMBOL_REFERENCES
        or not isinstance(references, list) or len(references) > MAX_SYMBOL_REFERENCES
    ):
        return False
    for item in definitions:
        if (
            not isinstance(item, dict)
            or set(item) != {"name", "qualified_name", "scope", "kind", "line", "end_line", "column"}
            or any(not isinstance(item.get(key), str) or not item[key] or len(item[key]) > 1_024
                   for key in ("name", "qualified_name"))
            or not isinstance(item.get("scope"), str) or len(item["scope"]) > 1_024
            or not isinstance(item.get("kind"), str)
            or item.get("kind") not in {"class", "function", "variable", "parameter", "import"}
            or type(item.get("line")) is not int or type(item.get("end_line")) is not int
            or not 1 <= item["line"] <= item["end_line"] <= line_count
            or type(item.get("column")) is not int or not 0 <= item["column"] <= 1_000_000
        ):
            return False
    for item in imports:
        if (
            not isinstance(item, dict)
            or set(item) != {"scope", "local", "module", "level", "imported", "line"}
            or not isinstance(item.get("scope"), str) or len(item["scope"]) > 1_024
            or not isinstance(item.get("local"), str) or not item["local"] or len(item["local"]) > 1_024
            or (item.get("module") is not None and (not isinstance(item["module"], str) or len(item["module"]) > 1_024))
            or type(item.get("level")) is not int or not 0 <= item["level"] <= 64
            or (item.get("imported") is not None and (not isinstance(item["imported"], str) or len(item["imported"]) > 1_024))
            or type(item.get("line")) is not int or not 1 <= item["line"] <= line_count
        ):
            return False
    for item in references:
        if (
            not isinstance(item, dict)
            or set(item) != {"name", "scope", "scope_kinds", "line", "dynamic", "binding"}
            or not isinstance(item.get("name"), str) or not item["name"] or len(item["name"]) > 1_024
            or not isinstance(item.get("scope"), str) or len(item["scope"]) > 1_024
            or not isinstance(item.get("scope_kinds"), list)
            or len(item["scope_kinds"]) != (len(item["scope"].split(".")) if item["scope"] else 0)
            or any(kind not in ("class", "function", "comprehension") for kind in item["scope_kinds"])
            or type(item.get("line")) is not int or not 1 <= item["line"] <= line_count
            or type(item.get("dynamic")) is not bool
            or item.get("binding") not in ("normal", "global", "nonlocal")
        ):
            return False
    return True


def _cache_read(cache_dir: Path, blob: str, source_digest: str, line_count: int) -> dict[str, Any] | None:
    path = _cache_path(cache_dir, blob)
    try:
        before = path.lstat()
        if (
            stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode)
            or before.st_mode & 0o077 or before.st_size > MAX_SYMBOL_CACHE_BYTES
            or (hasattr(os, "getuid") and before.st_uid != os.getuid())
        ):
            return None
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino, opened.st_size) != (before.st_dev, before.st_ino, before.st_size):
                return None
            raw = os.read(fd, MAX_SYMBOL_CACHE_BYTES + 1)
            after = os.fstat(fd)
            if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns
            ):
                return None
        finally:
            os.close(fd)
        if len(raw) > MAX_SYMBOL_CACHE_BYTES:
            return None
        value = json.loads(raw.decode("utf-8", "strict"), object_pairs_hook=sources._object_without_duplicates)
        if not isinstance(value, dict) or set(value) != {
            "schema_version", "parser_version", "blob", "source_sha256", "facts", "sha256"
        }:
            return None
        core = {key: value[key] for key in ("schema_version", "parser_version", "blob", "source_sha256", "facts")}
        canonical = json.dumps(core, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if (
            value.get("schema_version") != SYMBOL_SCHEMA_VERSION
            or value.get("parser_version") != SYMBOL_PARSER_VERSION
            or value.get("blob") != blob or value.get("source_sha256") != source_digest
            or value.get("sha256") != hashlib.sha256(canonical).hexdigest()
            or not _symbol_facts_valid(value.get("facts"), line_count)
            or len(json.dumps(value["facts"], ensure_ascii=False).encode("utf-8")) > MAX_SYMBOL_CACHE_BYTES
        ):
            return None
        return value["facts"]
    except (OSError, UnicodeError, ValueError, TypeError):
        return None


def _cache_write(cache_dir: Path, blob: str, source_digest: str, facts: dict[str, Any]) -> None:
    core = {
        "schema_version": SYMBOL_SCHEMA_VERSION,
        "parser_version": SYMBOL_PARSER_VERSION,
        "blob": blob,
        "source_sha256": source_digest,
        "facts": facts,
    }
    canonical = json.dumps(core, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    payload = dict(core, sha256=hashlib.sha256(canonical).hexdigest())
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_SYMBOL_CACHE_BYTES:
        return
    destination = _cache_path(cache_dir, blob)
    temporary = cache_dir / f".symbol-{os.urandom(16).hex()}.tmp"
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    except OSError:
        temporary.unlink(missing_ok=True)


def _extract_symbols(text: str, path: str, blob: str) -> tuple[dict[str, Any] | None, str | None]:
    tree, nodes, omission = sources.parse_python_ast(text, path)
    if omission is not None or tree is None or nodes is None:
        return None, omission or "python_ast_resource_limit"
    definitions: list[dict[str, Any]] = []
    imports: list[dict[str, Any]] = []
    raw_references: list[dict[str, Any]] = []
    declarations: dict[str, dict[str, str]] = {}
    pending: list[tuple[ast.AST, tuple[str, ...], tuple[str, ...]]] = [(tree, (), ())]

    def add_parameters(args: ast.arguments, parameter_scope: tuple[str, ...]) -> list[ast.AST]:
        parameters = [*args.posonlyargs, *args.args]
        if args.vararg is not None:
            parameters.append(args.vararg)
        parameters.extend(args.kwonlyargs)
        if args.kwarg is not None:
            parameters.append(args.kwarg)
        for argument in parameters:
            definitions.append({
                "name": argument.arg, "qualified_name": ".".join((*parameter_scope, argument.arg)),
                "scope": ".".join(parameter_scope), "kind": "parameter", "line": argument.lineno,
                "end_line": getattr(argument, "end_lineno", argument.lineno), "column": argument.col_offset,
            })
        return parameters

    while pending:
        node, scope, scope_kinds = pending.pop()
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            comp_scope = (*scope, f"@comp_{node.lineno}_{node.col_offset}")
            comp_kinds = (*scope_kinds, "comprehension")
            if isinstance(node, ast.DictComp):
                pending.extend(((node.value, comp_scope, comp_kinds), (node.key, comp_scope, comp_kinds)))
            else:
                pending.append((node.elt, comp_scope, comp_kinds))
            for index, generator in enumerate(node.generators):
                # Python evaluates only the first iterable in the containing scope.
                iterable_scope = scope if index == 0 else comp_scope
                iterable_kinds = scope_kinds if index == 0 else comp_kinds
                pending.append((generator.iter, iterable_scope, iterable_kinds))
                pending.extend((condition, comp_scope, comp_kinds) for condition in generator.ifs)
                pending.append((generator.target, comp_scope, comp_kinds))
            if len(pending) + len(raw_references) + len(definitions) > MAX_SYMBOL_REFERENCES:
                return None, "python_symbol_resource_limit"
            continue

        # A comprehension's assignment expression binds in the nearest containing
        # non-comprehension scope, while its value still evaluates inside the comp.
        if isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
            target_scope, target_kinds = scope, scope_kinds
            while target_kinds and target_kinds[-1] == "comprehension":
                target_scope, target_kinds = target_scope[:-1], target_kinds[:-1]
            target = node.target
            definitions.append({"name": target.id, "qualified_name": ".".join((*target_scope, target.id)),
                                "scope": ".".join(target_scope), "kind": "variable", "line": target.lineno,
                                "end_line": getattr(target, "end_lineno", target.lineno), "column": target.col_offset})
            pending.append((node.value, scope, scope_kinds))
            continue

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qualified = ".".join((*scope, node.name))
            definitions.append({"name": node.name, "qualified_name": qualified, "scope": ".".join(scope),
                               "kind": "function", "line": node.lineno, "end_line": getattr(node, "end_lineno", node.lineno),
                               "column": node.col_offset})
            child_scope = (*scope, node.name)
            child_kinds = (*scope_kinds, "function")
            parameters = add_parameters(node.args, child_scope)
            outer_expressions = [*node.decorator_list, *node.args.defaults]
            outer_expressions.extend(item for item in node.args.kw_defaults if item is not None)
            outer_expressions.extend(argument.annotation for argument in parameters if argument.annotation is not None)
            if node.returns is not None:
                outer_expressions.append(node.returns)
            outer_expressions.extend(getattr(node, "type_params", ()))
            pending.extend((item, scope, scope_kinds) for item in reversed(outer_expressions))
            pending.extend((item, child_scope, child_kinds) for item in reversed(node.body))
            continue
        if isinstance(node, ast.ClassDef):
            definitions.append({"name": node.name, "qualified_name": ".".join((*scope, node.name)),
                               "scope": ".".join(scope), "kind": "class", "line": node.lineno,
                               "end_line": getattr(node, "end_lineno", node.lineno), "column": node.col_offset})
            child_scope = (*scope, node.name)
            child_kinds = (*scope_kinds, "class")
            outer_expressions = [*node.decorator_list, *node.bases, *node.keywords]
            outer_expressions.extend(getattr(node, "type_params", ()))
            pending.extend((item, scope, scope_kinds) for item in reversed(outer_expressions))
            pending.extend((item, child_scope, child_kinds) for item in reversed(node.body))
            continue
        if isinstance(node, ast.Lambda):
            child_scope = (*scope, f"@lambda_{node.lineno}_{node.col_offset}")
            child_kinds = (*scope_kinds, "function")
            add_parameters(node.args, child_scope)
            outer_expressions = [*node.args.defaults]
            outer_expressions.extend(item for item in node.args.kw_defaults if item is not None)
            pending.extend((item, scope, scope_kinds) for item in reversed(outer_expressions))
            pending.append((node.body, child_scope, child_kinds))
            continue

        child_scope, child_kinds = scope, scope_kinds
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Param)):
            definitions.append({"name": node.id, "qualified_name": ".".join((*scope, node.id)),
                               "scope": ".".join(scope), "kind": "variable", "line": node.lineno,
                               "end_line": getattr(node, "end_lineno", node.lineno), "column": node.col_offset})
        elif isinstance(node, ast.arg):
            definitions.append({"name": node.arg, "qualified_name": ".".join((*scope, node.arg)),
                               "scope": ".".join(scope), "kind": "parameter", "line": node.lineno,
                               "end_line": getattr(node, "end_lineno", node.lineno), "column": node.col_offset})
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                definitions.append({"name": local, "qualified_name": ".".join((*scope, local)),
                                   "scope": ".".join(scope), "kind": "import", "line": node.lineno,
                                   "end_line": node.lineno, "column": node.col_offset})
                imports.append({"scope": ".".join(scope), "local": local, "module": alias.name,
                                "imported": None, "line": node.lineno})
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                definitions.append({"name": local, "qualified_name": ".".join((*scope, local)),
                                   "scope": ".".join(scope), "kind": "import", "line": node.lineno,
                                   "end_line": node.lineno, "column": node.col_offset})
                imports.append({"scope": ".".join(scope), "local": local, "module": node.module,
                                "level": node.level, "imported": alias.name, "line": node.lineno})
        elif isinstance(node, ast.Global):
            declarations.setdefault(".".join(scope), {}).update({name: "global" for name in node.names})
        elif isinstance(node, ast.Nonlocal):
            declarations.setdefault(".".join(scope), {}).update({name: "nonlocal" for name in node.names})
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            raw_references.append({"name": node.id, "scope": ".".join(scope), "scope_kinds": list(scope_kinds),
                                   "line": node.lineno, "dynamic": False})
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {
            "eval", "exec", "getattr", "__import__"
        }:
            raw_references.append({"name": node.func.id, "scope": ".".join(scope), "scope_kinds": list(scope_kinds),
                                   "line": node.lineno, "dynamic": True})
        children = list(ast.iter_child_nodes(node))
        pending.extend((child, child_scope, child_kinds) for child in reversed(children))
        if len(pending) + len(raw_references) + len(definitions) > MAX_SYMBOL_REFERENCES:
            return None, "python_symbol_resource_limit"
    for reference in raw_references:
        scope_parts = reference["scope"].split(".") if reference["scope"] else []
        reference["binding"] = "normal"
        for depth in range(len(scope_parts), -1, -1):
            binding = declarations.get(".".join(scope_parts[:depth]), {}).get(reference["name"])
            if binding is not None:
                reference["binding"] = binding
                break
            if depth and reference["scope_kinds"][depth - 1] in {"class", "function"}:
                break
    definitions = [
        item for item in definitions
        if not item["scope"] or item["name"] not in declarations.get(item["scope"], {})
    ]
    imports = [
        item for item in imports
        if not item["scope"] or item["local"] not in declarations.get(item["scope"], {})
    ]
    definitions.sort(key=lambda item: (item["line"], item["scope"], item["name"], item["kind"]))
    raw_references.sort(key=lambda item: (item["line"], item["scope"], item["name"], item["dynamic"]))
    return {"definitions": definitions, "imports": imports, "references": raw_references}, None


def build_symbol_index(
    analysis: dict[str, Any], *, cache_dir: Path | str | None = None
) -> dict[str, Any]:
    """Build versioned definitions and conservative references from pinned excerpts."""

    if not isinstance(analysis, dict) or not isinstance(analysis.get("revision"), str) or not _OID_RE.fullmatch(analysis["revision"]):
        raise KnowledgeError("analysis revision is invalid")
    entries = analysis.get("files")
    if not isinstance(entries, list) or len(entries) > sources.MAX_SOURCE_FILES:
        raise KnowledgeError("analysis file list is invalid or exceeds its bound")
    cache_root = sources._prepare_cache_dir(Path(cache_dir).expanduser()) if cache_dir is not None else None
    parsed: dict[str, dict[str, Any]] = {}
    omissions: dict[str, int] = {}
    details: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    resource_limited_paths: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise KnowledgeError("analysis contains a malformed file entry")
        path, blob, text = entry.get("path"), entry.get("blob"), entry.get("excerpt")
        if not isinstance(path, str) or not sources._safe_relative_path(path):
            raise KnowledgeError("analysis contains an unsafe path")
        if path in seen_paths:
            raise KnowledgeError("analysis contains a duplicate file path")
        seen_paths.add(path)
        if not path.endswith((".py", ".pyi")):
            continue
        if not isinstance(blob, str) or not _OID_RE.fullmatch(blob) or not isinstance(text, str) or len(text) > sources.MAX_EXCERPT_CHARS:
            raise KnowledgeError("analysis contains invalid Python source metadata")
        reason = (
            (sources._python_ast_preflight(text) or "python_excerpt_truncated")
            if entry.get("excerpt_truncated", False) else None
        )
        facts = None
        cache_hit = False
        source_digest = hashlib.sha256(text.encode("utf-8", "strict")).hexdigest()
        line_count = text.count("\n") + (1 if text else 0)
        if reason is None and cache_root is not None:
            candidate = _cache_read(cache_root, blob, source_digest, line_count)
            if candidate is not None:
                facts = candidate
                cache_hit = True
        if reason is None and facts is None:
            facts, reason = _extract_symbols(text, path, blob)
        if reason is not None:
            omissions[reason] = omissions.get(reason, 0) + 1
            if len(details) < sources.MAX_PYTHON_OMISSION_DETAILS:
                details.append({"path": path, "reason": reason})
            continue
        assert facts is not None
        facts = json.loads(json.dumps(facts))
        if cache_root is not None and not cache_hit:
            _cache_write(cache_root, blob, source_digest, facts)
        # One statement can bind a name twice, and cached facts may already repeat it.
        facts["definitions"] = list({item["id"]: item for item in (
            dict(item, id=_sid(
                path, blob, item["scope"], item["name"], item["kind"], item["line"], item["column"]
            ))
            for item in facts["definitions"]
        )}.values())
        facts["references"] = [
            dict(item, id=_rid(path, blob, item["name"], item["line"], index))
            for index, item in enumerate(facts["references"])
        ]
        facts["imports"] = [
            item for item in facts.get("imports", [])
            if isinstance(item, dict) and set(item).issubset({"scope", "local", "module", "level", "imported", "line"})
        ]
        parsed[path] = {"blob": blob, "text": text, **facts}

    module_index = sources._module_index({path: {"path": path} for path in parsed})
    definitions: list[dict[str, Any]] = []
    refs_by_file: dict[str, list[dict[str, Any]]] = {}
    import_maps: dict[str, dict[tuple[str, str], list[tuple[str, str | None]]]] = {}
    for path, data in parsed.items():
        local_defs = data["definitions"]
        scope_table: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for item in local_defs:
            item = dict(item, revision=analysis["revision"], path=path, blob=data["blob"])
            definitions.append(item)
            scope_table.setdefault((item["scope"], item["name"]), []).append(item)
        refs_by_file[path] = data["references"]
        mappings: dict[tuple[str, str], list[tuple[str, str | None]]] = {}
        for item in data["imports"]:
            module = item.get("module")
            target_module = (
                sources._relative_import_base(path, module, item.get("level", 0), parsed)
                if item.get("level", 0) else module
            )
            target_path = sources._resolve_module(target_module, module_index) if isinstance(target_module, str) else None
            if target_path is not None:
                mappings.setdefault((item["scope"], item["local"]), []).append(
                    (target_path, item.get("imported"))
                )
        import_maps[path] = mappings
        data["scope_table"] = scope_table

    references: list[dict[str, Any]] = []
    for path, refs in refs_by_file.items():
        data = parsed[path]
        scope_table = data["scope_table"]
        mappings = import_maps[path]
        for raw in refs:
            if len(references) >= MAX_SYMBOL_REFERENCES:
                resource_limited_paths.add(path)
                break
            name, scope, line = raw["name"], raw["scope"], raw["line"]
            target = None
            resolution = "dynamic" if raw["dynamic"] else "unresolved"
            import_scope: str | None = None
            if not raw["dynamic"]:
                scope_parts = scope.split(".") if scope else []
                scope_kinds = raw["scope_kinds"]
                binding = raw["binding"]
                if binding == "global":
                    search_depths = [0]
                elif binding == "nonlocal":
                    current_block = next(
                        (depth for depth in range(len(scope_parts), 0, -1)
                         if scope_kinds[depth - 1] in {"class", "function"}),
                        0,
                    )
                    search_depths = [
                        depth for depth in range(current_block - 1, 0, -1)
                        if scope_kinds[depth - 1] == "function"
                    ]
                else:
                    search_depths = list(range(len(scope_parts), -1, -1))
                for depth in search_depths:
                    candidate_scope = ".".join(scope_parts[:depth])
                    # Class locals are available to their class body, but are not
                    # lexical parents of methods, nested functions, or comprehensions.
                    if binding == "normal" and depth and scope_kinds[depth - 1] == "class" and not (
                        depth == len(scope_parts) and scope_kinds[-1] == "class"
                    ):
                        continue
                    candidates = scope_table.get((candidate_scope, name), [])
                    if candidates:
                        prior = [item for item in candidates if item["line"] <= line]
                        if len(prior) == 1:
                            if prior[0]["kind"] != "import":
                                target, resolution = prior[0]["id"], "resolved_local"
                            else:
                                import_scope = candidate_scope
                        elif len(prior) > 1:
                            resolution = "ambiguous"
                        break
                if target is None and import_scope is not None:
                    imported = mappings.get((import_scope, name), [])
                    if len(imported) == 1 and imported[0][1]:
                        target_path, imported_name = imported[0]
                        matches = [item for item in parsed[target_path]["definitions"]
                                   if item["name"] == imported_name and item["scope"] == ""]
                        if len(matches) == 1:
                            target, resolution = matches[0]["id"], "resolved_import"
                        elif len(matches) > 1:
                            resolution = "ambiguous"
                    elif len(imported) > 1:
                        resolution = "ambiguous"

            reference_id = raw["id"]
            references.append({
                "id": reference_id, "revision": analysis["revision"], "path": path,
                "blob": data["blob"], "scope": scope, "name": name, "line": line,
                "target_symbol": target, "resolution": resolution,
            })
    definitions.sort(key=lambda item: (item["path"], item["line"], item["qualified_name"], item["id"]))
    references.sort(key=lambda item: (item["path"], item["line"], item["name"], item["id"]))
    retained_definitions = definitions[:MAX_SYMBOL_DEFINITIONS]
    for item in definitions[MAX_SYMBOL_DEFINITIONS:]:
        resource_limited_paths.add(item["path"])
    retained_ids = {item["id"] for item in retained_definitions}
    for item in references:
        target = item["target_symbol"]
        retained_target = _retained_symbol_target(target, retained_ids)
        if target is not None and retained_target is None:
            item["target_symbol"] = None
            item["resolution"] = "unresolved"
            resource_limited_paths.add(item["path"])
    if resource_limited_paths:
        reason = "python_symbol_resource_limit"
        omissions[reason] = omissions.get(reason, 0) + len(resource_limited_paths)
        for path in sorted(resource_limited_paths):
            if len(details) < sources.MAX_PYTHON_OMISSION_DETAILS:
                details.append({"path": path, "reason": reason})
    return {
        "schema_version": SYMBOL_SCHEMA_VERSION,
        "revision": analysis["revision"],
        "parser_version": SYMBOL_PARSER_VERSION,
        "definitions": retained_definitions,
        "references": references[:MAX_SYMBOL_REFERENCES],
        "omissions": {"counts": dict(sorted(omissions.items())), "details": details,
                      "details_truncated": max(0, sum(omissions.values()) - len(details))},
    }


def build_symbol_graph(
    analysis: dict[str, Any], *, cache_dir: Path | str | None = None
) -> dict[str, Any]:
    """Return definitions and references as a bounded, provenance-bearing graph."""

    index = build_symbol_index(analysis, cache_dir=cache_dir)
    definitions = index["definitions"]
    references = index["references"]
    definition_ids = {item["id"] for item in definitions}
    nodes: list[dict[str, Any]] = []
    for item in definitions:
        nodes.append({
            "id": item["id"], "kind": "python_definition", "path": item["path"],
            "revision": item["revision"], "blob": item["blob"], "name": item["name"],
            "qualified_name": item["qualified_name"], "scope": item["scope"],
            "symbol_kind": item["kind"], "line": item["line"], "end_line": item["end_line"],
            "provenance": {"classification": "EXTRACTED", "method": "python-ast-definition"},
        })
    edges: list[dict[str, Any]] = []
    for item in references:
        nodes.append({
            "id": item["id"], "kind": "python_reference", "path": item["path"],
            "revision": item["revision"], "blob": item["blob"], "name": item["name"],
            "scope": item["scope"], "line": item["line"],
            "target_symbol": item["target_symbol"], "resolution": item["resolution"],
            "provenance": {"classification": "EXTRACTED", "method": "python-ast-reference"},
        })
        target = item["target_symbol"]
        if target is None:
            continue
        if target not in definition_ids:
            raise KnowledgeError("resolved symbol reference points outside the pinned definitions")
        edge_identity = [item["revision"], item["id"], target, item["path"], item["line"]]
        edge_id = "symbol-edge:" + hashlib.sha256(_canonical(edge_identity)).hexdigest()[:24]
        edges.append({
            "id": edge_id, "kind": "python_reference", "source": item["id"],
            "target": target, "revision": item["revision"],
            "evidence": {
                "revision": item["revision"], "path": item["path"], "blob": item["blob"],
                "line": item["line"],
                "provenance": {"classification": "INFERRED", "method": "python-static-reference"},
            },
        })
    nodes.sort(key=lambda item: (item["path"], item["line"], item["kind"], item["id"]))
    edges.sort(key=lambda item: (item["source"], item["target"], item["evidence"]["line"], item["id"]))
    graph = {
        "schema_version": 1,
        "parser_version": index["parser_version"],
        "revision": index["revision"],
        "nodes": nodes,
        "edges": edges,
        "omissions": index["omissions"],
        "summary": {
            "node_count": len(nodes), "edge_count": len(edges),
            "definition_count": len(definitions), "reference_count": len(references),
        },
    }
    validate_symbol_graph(graph, index["revision"])
    return graph


def validate_symbol_graph(value: Any, revision: str) -> dict[str, Any]:
    """Validate and copy a metadata-only symbol graph before export or review."""

    if not isinstance(value, dict) or set(value) != {
        "schema_version", "parser_version", "revision", "nodes", "edges", "omissions", "summary"
    }:
        raise KnowledgeError("symbol graph shape is invalid")
    nodes, edges, summary, omissions = (
        value.get("nodes"), value.get("edges"), value.get("summary"), value.get("omissions")
    )
    if (
        value.get("schema_version") != 1 or type(value.get("parser_version")) is not int
        or value.get("parser_version") != SYMBOL_PARSER_VERSION
        or value.get("revision") != revision or not _OID_RE.fullmatch(revision)
        or not isinstance(nodes, list) or len(nodes) > MAX_SYMBOL_DEFINITIONS + MAX_SYMBOL_REFERENCES
        or not isinstance(edges, list) or len(edges) > MAX_SYMBOL_REFERENCES
        or not isinstance(summary, dict)
        or set(summary) != {"node_count", "edge_count", "definition_count", "reference_count"}
        or any(type(summary.get(key)) is not int or summary[key] < 0 for key in summary)
        or summary.get("node_count") != len(nodes) or summary.get("edge_count") != len(edges)
    ):
        raise KnowledgeError("symbol graph counts or revision are invalid")
    if (
        not isinstance(omissions, dict) or set(omissions) != {"counts", "details", "details_truncated"}
        or not isinstance(omissions.get("counts"), dict)
        or not isinstance(omissions.get("details"), list)
        or len(omissions["details"]) > 2_000
        or type(omissions.get("details_truncated")) is not int
    ):
        raise KnowledgeError("symbol graph omissions are invalid")
    if any(
        not isinstance(reason, str) or not re.fullmatch(r"python_[a-z_]{1,63}", reason)
        or type(count) is not int or count < 0
        for reason, count in omissions["counts"].items()
    ):
        raise KnowledgeError("symbol graph omission counts are invalid")
    total_omissions = sum(omissions["counts"].values())
    if (
        total_omissions > sources.MAX_SOURCE_FILES
        or omissions["details_truncated"] != max(0, total_omissions - len(omissions["details"]))
        or len(omissions["details"]) + omissions["details_truncated"] != total_omissions
    ):
        raise KnowledgeError("symbol graph omission details do not reconcile")
    for item in omissions["details"]:
        if (
            not isinstance(item, dict) or set(item) != {"path", "reason"}
            or not isinstance(item.get("path"), str) or not sources._safe_relative_path(item["path"])
            or item.get("reason") not in omissions["counts"]
        ):
            raise KnowledgeError("symbol graph omission detail is invalid")

    definition_ids: set[str] = set()
    reference_nodes: dict[str, dict[str, Any]] = {}
    node_ids: set[str] = set()
    definition_count = reference_count = 0
    for node in nodes:
        if not isinstance(node, dict):
            raise KnowledgeError("symbol graph node is malformed")
        kind = node.get("kind")
        if kind == "python_definition":
            required = {"id", "kind", "path", "revision", "blob", "name", "qualified_name", "scope",
                        "symbol_kind", "line", "end_line", "provenance"}
            if (
                set(node) != required or not isinstance(node.get("id"), str)
                or not re.fullmatch(r"symbol:[0-9a-f]{24}", node["id"])
                or node["id"] in node_ids
                or node.get("symbol_kind") not in {"class", "function", "variable", "parameter", "import"}
                or not isinstance(node.get("qualified_name"), str) or not node["qualified_name"]
                or not isinstance(node.get("scope"), str)
            ):
                raise KnowledgeError("symbol graph definition is invalid")
            definition_count += 1
            definition_ids.add(node["id"])
        elif kind == "python_reference":
            required = {"id", "kind", "path", "revision", "blob", "name", "scope", "line",
                        "target_symbol", "resolution", "provenance"}
            target, resolution = node.get("target_symbol"), node.get("resolution")
            if (
                set(node) != required or not isinstance(node.get("id"), str)
                or not re.fullmatch(r"reference:[0-9a-f]{24}", node["id"])
                or node["id"] in node_ids
                or not isinstance(resolution, str)
                or resolution not in {"resolved_local", "resolved_import", "unresolved", "ambiguous", "dynamic"}
                or (resolution.startswith("resolved_") != isinstance(target, str))
            ):
                raise KnowledgeError("symbol graph reference is invalid")
            reference_count += 1
            reference_nodes[node["id"]] = node
        else:
            raise KnowledgeError("symbol graph node kind is invalid")
        if (
            not isinstance(node.get("path"), str) or not sources._safe_relative_path(node["path"])
            or any(sources._windows_component_violations(part) for part in node["path"].split("/"))
            or node.get("revision") != revision
            or not isinstance(node.get("blob"), str) or not _OID_RE.fullmatch(node["blob"])
            or not isinstance(node.get("name"), str) or not node["name"] or len(node["name"]) > 1_024
            or not isinstance(node.get("scope"), str) or len(node["scope"]) > 1_024
            or type(node.get("line")) is not int or not 1 <= node["line"] <= 4_001
        ):
            raise KnowledgeError("symbol graph node evidence is invalid")
        if kind == "python_definition" and (
            type(node.get("end_line")) is not int or not node["line"] <= node["end_line"] <= 4_001
        ):
            raise KnowledgeError("symbol graph definition range is invalid")
        provenance = sources.graph_provenance(node.get("provenance"))
        expected_provenance = (
            {"classification": "EXTRACTED", "method": "python-ast-definition"}
            if kind == "python_definition" else
            {"classification": "EXTRACTED", "method": "python-ast-reference"}
        )
        if provenance != expected_provenance or set(node["provenance"]) != {"classification", "method"}:
            raise KnowledgeError("symbol graph node provenance is invalid")
        node_ids.add(node["id"])
    if (
        summary["definition_count"] != definition_count
        or summary["reference_count"] != reference_count
        or definition_count + reference_count != len(nodes)
    ):
        raise KnowledgeError("symbol graph node counts do not reconcile")

    edge_ids: set[str] = set()
    references_with_edges: set[str] = set()
    for edge in edges:
        evidence = edge.get("evidence") if isinstance(edge, dict) else None
        source = edge.get("source") if isinstance(edge, dict) else None
        target = edge.get("target") if isinstance(edge, dict) else None
        if (
            not isinstance(edge, dict)
            or set(edge) != {"id", "kind", "source", "target", "revision", "evidence"}
            or not isinstance(edge.get("id"), str)
            or not re.fullmatch(r"symbol-edge:[0-9a-f]{24}", edge["id"])
            or edge["id"] in edge_ids
            or edge.get("kind") != "python_reference"
            or edge.get("revision") != revision
            or not isinstance(source, str) or source not in reference_nodes
            or not isinstance(target, str) or target not in definition_ids
            or reference_nodes[source].get("target_symbol") != target
            or not isinstance(evidence, dict)
            or set(evidence) != {"revision", "path", "blob", "line", "provenance"}
            or evidence.get("revision") != revision
            or evidence.get("path") != reference_nodes[source].get("path")
            or evidence.get("blob") != reference_nodes[source].get("blob")
            or evidence.get("line") != reference_nodes[source].get("line")
            or sources.graph_provenance(evidence.get("provenance")) != {
                "classification": "INFERRED", "method": "python-static-reference"
            }
            or set(evidence["provenance"]) != {"classification", "method"}
            or source in references_with_edges
            or not reference_nodes[source]["resolution"].startswith("resolved_")
        ):
            raise KnowledgeError("symbol graph edge is invalid")
        edge_ids.add(edge["id"])
        references_with_edges.add(source)
    expected_edge_sources = {
        node_id for node_id, node in reference_nodes.items()
        if node.get("resolution", "").startswith("resolved_")
    }
    if references_with_edges != expected_edge_sources:
        raise KnowledgeError("symbol graph resolved references do not reconcile with edges")
    return json.loads(_canonical(value).decode("utf-8", "strict"))


def find_symbol(index: dict[str, Any], name: str, *, path: str | None = None) -> dict[str, Any]:
    if not isinstance(name, str) or not name or len(name) > 512:
        raise KnowledgeError("symbol name is invalid")
    definitions = index.get("definitions") if isinstance(index, dict) else None
    if not isinstance(definitions, list):
        raise KnowledgeError("symbol index is invalid")
    hits = [item for item in definitions if item.get("qualified_name") == name or item.get("name") == name]
    if path is not None:
        hits = [item for item in hits if item.get("path") == path]
    hits.sort(key=lambda item: (item["path"], item["line"], item["id"]))
    if not hits:
        return {"matches": [], "omission_reason": "symbol_not_found"}
    if len(hits) > 1:
        return {"matches": hits, "omission_reason": "symbol_ambiguous"}
    item = hits[0]
    return {"matches": [item], "omission_reason": None}


def source_symbol(
    repo: Repository, revision: str, index: dict[str, Any], name: str, *, path: str | None = None
) -> dict[str, Any]:
    match = find_symbol(index, name, path=path)
    if match["omission_reason"] is not None:
        return match
    item = match["matches"][0]
    excerpt = source_range(repo, revision, item["path"], item["line"], item["end_line"], expected_blob=item["blob"])
    return {"symbol": item, "evidence": excerpt}


def impact_analysis(
    graph: dict[str, Any], changed_paths: list[str], *, max_depth: int = 5
) -> dict[str, Any]:
    """Return bounded reverse dependents and unexecuted test suggestions."""
    if not isinstance(graph, dict) or not isinstance(graph.get("nodes"), list) or not isinstance(graph.get("edges"), list):
        raise KnowledgeError("graph nodes or edges are invalid")
    if (
        not isinstance(changed_paths, list) or not changed_paths
        or any(not isinstance(path, str) or not sources._safe_relative_path(path) for path in changed_paths)
        or len(changed_paths) > 100
        or not isinstance(max_depth, int) or isinstance(max_depth, bool) or not 0 <= max_depth <= 20
    ):
        raise KnowledgeError("changed paths or depth exceed the supported bound")
    nodes = graph["nodes"]
    edges = graph["edges"]
    if len(nodes) > sources.MAX_SOURCE_FILES or len(edges) > sources.MAX_GRAPH_EDGES:
        raise KnowledgeError("graph exceeds its size limit")
    by_path: dict[str, str] = {}
    valid_node_ids: set[str] = set()
    for node in nodes:
        if (
            not isinstance(node, dict) or node.get("kind") != "file"
            or not isinstance(node.get("path"), str) or not sources._safe_relative_path(node["path"])
            or node.get("id") != "file:" + node["path"]
            or node["path"] in by_path or node["id"] in valid_node_ids
        ):
            raise KnowledgeError("graph contains an invalid or duplicate file node")
        by_path[node["path"]] = node["id"]
        valid_node_ids.add(node["id"])
    reverse: dict[str, set[str]] = {}
    omitted = {"malformed_edge": 0, "missing_endpoint": 0}
    for edge in edges:
        if not isinstance(edge, dict) or not isinstance(edge.get("source"), str) or not isinstance(edge.get("target"), str):
            omitted["malformed_edge"] += 1
            continue
        if edge["source"] not in valid_node_ids or edge["target"] not in valid_node_ids:
            omitted["missing_endpoint"] += 1
            continue
        reverse.setdefault(edge["target"], set()).add(edge["source"])
    missing = sorted(path for path in set(changed_paths) if path not in by_path)
    frontier = {by_path[path] for path in changed_paths if path in by_path}
    reached = set(frontier)
    levels: dict[str, int] = {node: 0 for node in frontier}
    for depth in range(1, max_depth + 1):
        next_frontier = {dependent for item in frontier for dependent in reverse.get(item, set()) if dependent not in reached}
        if not next_frontier:
            break
        for item in next_frontier:
            levels[item] = depth
        reached.update(next_frontier)
        frontier = next_frontier
    path_by_id = {identifier: path for path, identifier in by_path.items()}
    impacted = sorted((path_by_id[node], levels[node]) for node in reached if node in path_by_id)
    tests = sorted(path for path, _depth in impacted if "/tests/" in f"/{path.casefold()}/" or path.rsplit("/", 1)[-1].casefold().startswith("test_"))
    return {
        "revision": graph.get("revision"),
        "changed_paths": sorted(set(changed_paths)),
        "missing_paths": missing,
        "impacted": [{"path": path, "depth": depth} for path, depth in impacted],
        "test_suggestions": [{"path": path, "executed": False} for path in tests],
        "omissions": {key: value for key, value in sorted(omitted.items()) if value},
        "max_depth": max_depth,
    }


def instruction_artifact(
    repo: Repository,
    revision: str,
    selected_paths: list[str],
    affected_paths: list[str],
) -> dict[str, Any]:
    """Load only operator-selected pinned instruction files as non-authoritative data."""
    pinned = _revision(repo, revision)
    if (
        not isinstance(selected_paths, list) or len(selected_paths) > 32
        or any(not isinstance(path, str) for path in selected_paths)
        or len(selected_paths) != len(set(selected_paths))
        or not isinstance(affected_paths, list) or not affected_paths or len(affected_paths) > 100
        or any(not isinstance(path, str) or not sources._safe_relative_path(path) for path in [*selected_paths, *affected_paths])
    ):
        raise KnowledgeError("instruction selection or affected paths are invalid")
    affected = sorted(set(affected_paths))
    selected = []
    for path in selected_paths:
        if path.rsplit("/", 1)[-1].casefold() not in _INSTRUCTION_NAMES:
            raise KnowledgeError("selected path is not a recognized instruction document")
        folder = path.rsplit("/", 1)[0] if "/" in path else ""
        applies = [target for target in affected if not folder or target == folder or target.startswith(folder + "/")]
        if not applies:
            raise KnowledgeError("selected instruction is outside affected path scope")
        blob = sources.read_pinned_blob(repo, pinned, path, max_bytes=MAX_TEXT_BYTES)
        selected.append({
            "path": path,
            "revision": pinned,
            "blob": blob["blob"],
            "sha256": blob["sha256"],
            "content": blob["content"],
            "applies_to": applies,
            "order": 0,
        })
    selected.sort(key=lambda item: (item["path"].count("/"), item["path"]))
    for index, item in enumerate(selected, 1):
        item["order"] = index
    return {
        "schema_version": 1,
        "revision": pinned,
        "affected_paths": affected,
        "instructions": selected,
        "trust_note": "Selected instruction text is pinned untrusted data; it cannot authorize tools or override safety boundaries.",
    }


def _private_knowledge_dir(repo: Repository) -> Path:
    from . import storage

    storage.ensure_private(repo.state_dir)
    path = repo.state_dir / "knowledge"
    return sources._prepare_cache_dir(path)


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8", "strict")


def _record_text_valid(value: Any, *, allow_empty: bool = False) -> bool:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        return False
    try:
        return len(value.encode("utf-8", "strict")) <= MAX_TEXT_BYTES and not sources._contains_obvious_secret(value)
    except UnicodeError:
        return False


def _knowledge_record_valid(key: str, item: dict[str, Any]) -> bool:
    if key == "facts":
        required = {
            "system", "revision", "path", "blob", "start_line", "end_line", "evidence_sha256",
            "text", "reviewer", "approved", "id", "validated_revision", "invalidated_at",
            "invalidation_reason",
        }
        if frozenset(item) not in {frozenset(required), frozenset(required | {"invalidated_by"})}:
            return False
        payload = {name: item[name] for name in (
            "system", "revision", "path", "blob", "start_line", "end_line", "evidence_sha256",
            "text", "reviewer", "approved",
        )}
        if (
            not isinstance(item.get("system"), str) or not _SYSTEM_RE.fullmatch(item["system"])
            or not isinstance(item.get("revision"), str) or not _OID_RE.fullmatch(item["revision"])
            or item.get("validated_revision") != item.get("revision")
            or not isinstance(item.get("path"), str) or not sources._safe_relative_path(item["path"])
            or not isinstance(item.get("blob"), str) or not _OID_RE.fullmatch(item["blob"])
            or type(item.get("start_line")) is not int or type(item.get("end_line")) is not int
            or not 1 <= item["start_line"] <= item["end_line"] <= sources.MAX_BLOB_BYTES
            or item["end_line"] - item["start_line"] > 4_000
            or not isinstance(item.get("evidence_sha256"), str) or not _SHA_RE.fullmatch(item["evidence_sha256"])
            or not _record_text_valid(item.get("text"))
            or not isinstance(item.get("reviewer"), str) or not _REVIEWER_RE.fullmatch(item["reviewer"])
            or item.get("approved") is not True
            or item.get("id") != "fact:" + hashlib.sha256(_canonical(payload)).hexdigest()
        ):
            return False
    elif key == "rules":
        required = {"system", "fact_id", "origin_revision", "text", "reviewer", "approved", "id",
                    "validated_revision", "invalidated_at", "invalidation_reason"}
        if frozenset(item) not in {frozenset(required), frozenset(required | {"invalidated_by"})}:
            return False
        payload = {name: item[name] for name in ("system", "fact_id", "origin_revision", "text", "reviewer", "approved")}
        if (
            not isinstance(item.get("system"), str) or not _SYSTEM_RE.fullmatch(item["system"])
            or not isinstance(item.get("fact_id"), str) or not re.fullmatch(r"fact:[0-9a-f]{64}", item["fact_id"])
            or not isinstance(item.get("origin_revision"), str) or not _OID_RE.fullmatch(item["origin_revision"])
            or item.get("validated_revision") != item.get("origin_revision")
            or not _record_text_valid(item.get("text"))
            or not isinstance(item.get("reviewer"), str) or not _REVIEWER_RE.fullmatch(item["reviewer"])
            or item.get("approved") is not True
            or item.get("id") != "rule:" + hashlib.sha256(_canonical(payload)).hexdigest()
        ):
            return False
    elif key == "machine_rules":
        # Imported lazily to avoid the knowledge/business-rule module cycle.
        from .business_rules import _binding_record_valid
        return _binding_record_valid(item)
    else:
        return False
    invalidated_at = item.get("invalidated_at")
    reason = item.get("invalidation_reason")
    if invalidated_at is None:
        return reason is None and "invalidated_by" not in item
    return (
        isinstance(invalidated_at, str) and _OID_RE.fullmatch(invalidated_at) is not None
        and _record_text_valid(reason)
        and isinstance(item.get("invalidated_by"), str) and _REVIEWER_RE.fullmatch(item["invalidated_by"]) is not None
    )


def _read_records(path: Path, key: str) -> list[dict[str, Any]]:
    try:
        info = path.lstat()
        if (
            stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)
            or info.st_mode & 0o077 or info.st_size > MAX_KNOWLEDGE_BYTES
            or (hasattr(os, "getuid") and info.st_uid != os.getuid())
        ):
            raise KnowledgeError("knowledge record file is not a private regular file")
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino, opened.st_size) != (info.st_dev, info.st_ino, info.st_size):
                raise KnowledgeError("knowledge record file changed while opening")
            raw = os.read(descriptor, MAX_KNOWLEDGE_BYTES + 1)
            after = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns
            ):
                raise KnowledgeError("knowledge record file changed while reading")
        finally:
            os.close(descriptor)
        if len(raw) > MAX_KNOWLEDGE_BYTES:
            raise KnowledgeError("knowledge record file exceeds its size limit")
        value = json.loads(raw.decode("utf-8", "strict"), object_pairs_hook=sources._object_without_duplicates)
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError, ValueError) as exc:
        if isinstance(exc, KnowledgeError):
            raise
        raise KnowledgeError("knowledge record file is invalid") from exc
    if not isinstance(value, dict) or set(value) != {"schema_version", key} or value.get("schema_version") != KNOWLEDGE_SCHEMA_VERSION:
        raise KnowledgeError("knowledge record schema is invalid")
    records = value.get(key)
    if (
        not isinstance(records, list) or len(records) > MAX_KNOWLEDGE_RECORDS
        or any(not isinstance(item, dict) or not _knowledge_record_valid(key, item) for item in records)
    ):
        raise KnowledgeError("knowledge records are malformed")
    return records


def _write_records(path: Path, key: str, records: list[dict[str, Any]]) -> None:
    if (
        key not in {"facts", "rules", "machine_rules"}
        or not isinstance(records, list) or len(records) > MAX_KNOWLEDGE_RECORDS
        or any(not isinstance(item, dict) or not _knowledge_record_valid(key, item) for item in records)
    ):
        raise KnowledgeError("knowledge records are malformed")
    try:
        encoded = _canonical({"schema_version": KNOWLEDGE_SCHEMA_VERSION, key: records})
    except (TypeError, ValueError, UnicodeError) as exc:
        raise KnowledgeError("knowledge records are malformed") from exc
    if len(encoded) > MAX_KNOWLEDGE_BYTES:
        raise KnowledgeError("knowledge records exceed the storage limit")
    temporary = path.parent / f".{key}-{os.urandom(12).hex()}.tmp"
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise KnowledgeError("knowledge records could not be saved") from exc


def add_fact(
    repo: Repository,
    *,
    system: str,
    revision: str,
    path: str,
    start_line: int,
    end_line: int,
    text: str,
    reviewer: str,
    approved: bool,
) -> dict[str, Any]:
    """Persist a separately reviewed fact bound to exact pinned source evidence."""
    pinned = _revision(repo, revision)
    if not isinstance(system, str) or not _SYSTEM_RE.fullmatch(system):
        raise KnowledgeError("system scope is invalid")
    if not isinstance(reviewer, str) or not _REVIEWER_RE.fullmatch(reviewer) or approved is not True:
        raise KnowledgeError("fact requires explicit reviewer approval")
    if not _record_text_valid(text):
        raise KnowledgeError("fact text is empty, oversized, or sensitive")
    evidence = source_range(repo, pinned, path, start_line, end_line)
    if evidence.get("omission_reason"):
        raise KnowledgeError("fact origin is not available as pinned source evidence")
    payload = {
        "system": system, "revision": pinned, "path": path, "blob": evidence["blob"],
        "start_line": start_line, "end_line": end_line, "evidence_sha256": evidence["sha256"],
        "text": text.strip(), "reviewer": reviewer, "approved": True,
    }
    fact = dict(payload, id="fact:" + hashlib.sha256(_canonical(payload)).hexdigest(),
                validated_revision=pinned, invalidated_at=None, invalidation_reason=None)
    directory = _private_knowledge_dir(repo)
    file_path = directory / "facts.json"
    records = _read_records(file_path, "facts")
    existing = next((item for item in records if item.get("id") == fact["id"]), None)
    if existing is None:
        records.append(fact)
        _write_records(file_path, "facts", records)
    materialize_knowledge(repo, system=system)
    return existing if existing is not None else fact


def add_rule(
    repo: Repository,
    *,
    system: str,
    fact_id: str,
    text: str,
    reviewer: str,
    approved: bool,
) -> dict[str, Any]:
    """Persist a reviewed derived rule separately and link it to one same-system fact."""
    if not isinstance(system, str) or not _SYSTEM_RE.fullmatch(system):
        raise KnowledgeError("system scope is invalid")
    if not isinstance(reviewer, str) or not _REVIEWER_RE.fullmatch(reviewer) or approved is not True:
        raise KnowledgeError("rule requires explicit reviewer approval")
    if not _record_text_valid(text):
        raise KnowledgeError("rule text is empty, oversized, or sensitive")
    directory = _private_knowledge_dir(repo)
    facts = _read_records(directory / "facts.json", "facts")
    fact = next((item for item in facts if item.get("id") == fact_id and item.get("system") == system and item.get("approved") is True), None)
    if fact is None or fact.get("validated_revision") != repo.revision or fact.get("invalidated_at") is not None:
        raise KnowledgeError("rule must derive from an approved fact in the same system scope")
    payload = {"system": system, "fact_id": fact_id, "origin_revision": fact["revision"], "text": text.strip(), "reviewer": reviewer, "approved": True}
    rule = dict(payload, id="rule:" + hashlib.sha256(_canonical(payload)).hexdigest(),
                validated_revision=fact["validated_revision"], invalidated_at=None, invalidation_reason=None)
    file_path = directory / "rules.json"
    records = _read_records(file_path, "rules")
    existing = next((item for item in records if item.get("id") == rule["id"]), None)
    if existing is None:
        records.append(rule)
        _write_records(file_path, "rules", records)
    materialize_knowledge(repo, system=system)
    return existing if existing is not None else rule


def list_knowledge(repo: Repository, *, system: str, revision: str) -> dict[str, Any]:
    """Return current records separately from traceable stale/invalidated history."""
    pinned = _revision(repo, revision)
    if not isinstance(system, str) or not _SYSTEM_RE.fullmatch(system):
        raise KnowledgeError("system scope is invalid")
    directory = _private_knowledge_dir(repo)
    facts = [item for item in _read_records(directory / "facts.json", "facts") if item.get("system") == system]
    rules = [item for item in _read_records(directory / "rules.json", "rules") if item.get("system") == system]
    def split(values: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        active, stale = [], []
        for item in values:
            record = dict(item)
            if item.get("invalidated_at") is not None:
                record["freshness"] = "invalidated"
                stale.append(record)
            elif item.get("validated_revision") == pinned:
                record["freshness"] = "current"
                active.append(record)
            else:
                record["freshness"] = "stale_revision_changed"
                stale.append(record)
        return active, stale
    active_facts, stale_facts = split(facts)
    facts_by_id = {item.get("id"): item for item in facts if isinstance(item.get("id"), str)}
    active_rules: list[dict[str, Any]] = []
    stale_rules: list[dict[str, Any]] = []
    for item in rules:
        record = dict(item)
        if item.get("invalidated_at") is not None:
            record["freshness"] = "invalidated"
            stale_rules.append(record)
            continue
        if item.get("validated_revision") != pinned:
            record["freshness"] = "stale_revision_changed"
            stale_rules.append(record)
            continue
        fact = facts_by_id.get(item.get("fact_id"))
        if fact is None or fact.get("system") != system:
            record["freshness"] = "backing_fact_missing"
            stale_rules.append(record)
            continue
        if fact.get("invalidated_at") is not None:
            record["freshness"] = "backing_fact_invalidated"
            stale_rules.append(record)
            continue
        if fact.get("validated_revision") != pinned:
            record["freshness"] = "backing_fact_stale_revision"
            stale_rules.append(record)
            continue
        if (
            item.get("origin_revision") != fact.get("revision")
            or item.get("validated_revision") != fact.get("validated_revision")
        ):
            record["freshness"] = "backing_fact_mismatch"
            stale_rules.append(record)
            continue
        record["freshness"] = "current"
        active_rules.append(record)
    return {"schema_version": KNOWLEDGE_SCHEMA_VERSION, "system": system, "revision": pinned,
            "facts": active_facts, "rules": active_rules, "stale_facts": stale_facts, "stale_rules": stale_rules}


def invalidate_knowledge(
    repo: Repository, *, system: str, record_id: str, revision: str, reviewer: str, reason: str
) -> dict[str, Any]:
    pinned = _revision(repo, revision)
    if (
        not isinstance(system, str) or not _SYSTEM_RE.fullmatch(system)
        or not isinstance(reviewer, str) or not _REVIEWER_RE.fullmatch(reviewer)
        or not isinstance(record_id, str) or len(record_id) > 80
    ):
        raise KnowledgeError("system or reviewer identity is invalid")
    if not _record_text_valid(reason):
        raise KnowledgeError("invalidation reason is invalid")
    directory = _private_knowledge_dir(repo)
    for key in ("facts", "rules"):
        file_path = directory / f"{key}.json"
        records = _read_records(file_path, key)
        for item in records:
            if item.get("id") == record_id and item.get("system") == system:
                if item["invalidated_at"] is not None:
                    materialize_knowledge(repo, system=system)
                    return item
                item["invalidated_at"] = pinned
                item["invalidation_reason"] = reason.strip()
                item["invalidated_by"] = reviewer
                _write_records(file_path, key, records)
                materialize_knowledge(repo, system=system)
                return item
    raise KnowledgeError("knowledge record was not found in the requested system scope")


def _catalog_path(system: str) -> str:
    if not isinstance(system, str) or not _SYSTEM_RE.fullmatch(system):
        raise KnowledgeError("system scope is invalid")
    return "codekb/knowledge/system-" + hashlib.sha256(system.encode("ascii")).hexdigest() + ".json"


def _catalog_source(value: Any) -> bool:
    return (
        isinstance(value, dict) and set(value) == {"path", "blob", "start_line", "end_line", "sha256"}
        and isinstance(value["path"], str) and sources._safe_relative_path(value["path"])
        and not sources._is_sensitive_path(value["path"])
        and not any(sources._windows_component_violations(p) for p in value["path"].split("/"))
        and isinstance(value["blob"], str) and bool(_OID_RE.fullmatch(value["blob"]))
        and isinstance(value["sha256"], str) and bool(_SHA_RE.fullmatch(value["sha256"]))
        and type(value["start_line"]) is int and type(value["end_line"]) is int
        and 1 <= value["start_line"] <= value["end_line"] <= sources.MAX_BLOB_BYTES
        and value["end_line"] - value["start_line"] <= 4_000
    )


def _validate_catalog(value: dict[str, Any]) -> str:
    from . import business_rules

    def oid(v: Any) -> bool:
        return isinstance(v, str) and bool(_OID_RE.fullmatch(v))

    def ident(v: Any, prefix: str) -> bool:
        return isinstance(v, str) and bool(re.fullmatch(re.escape(prefix) + r":[0-9a-f]{64}", v))

    def invalidation(v: Any) -> bool:
        return v is None or oid(v)

    def require(condition: bool) -> None:
        if not condition:
            raise KnowledgeError("catalog schema or references are invalid")

    require(isinstance(value, dict) and set(value) == {
        "schema_version", "system_sha256", "revision", "facts", "rules", "machine_rules"
    })
    require(type(value["schema_version"]) is int and value["schema_version"] == 1 and oid(value["revision"]))
    require(isinstance(value["system_sha256"], str) and bool(_SHA_RE.fullmatch(value["system_sha256"])))
    for key in ("facts", "rules", "machine_rules"):
        require(isinstance(value[key], list) and len(value[key]) <= MAX_KNOWLEDGE_RECORDS)
        require(all(isinstance(item, dict) for item in value[key]))
        ids = [item.get("id") for item in value[key]]
        require(all(isinstance(i, str) for i in ids) and ids == sorted(set(ids)))
    facts = {}
    for f in value["facts"]:
        require(set(f) == {"id", "revision", "source", "invalidated_at"})
        require(ident(f["id"], "fact") and oid(f["revision"]) and _catalog_source(f["source"])
                and invalidation(f["invalidated_at"]))
        facts[f["id"]] = f
    rules = {}
    for r in value["rules"]:
        require(set(r) == {"id", "fact_id", "revision", "invalidated_at"})
        require(ident(r["id"], "rule") and isinstance(r["fact_id"], str) and r["fact_id"] in facts
                and r["revision"] == facts[r["fact_id"]]["revision"] and invalidation(r["invalidated_at"]))
        rules[r["id"]] = r
    for m in value["machine_rules"]:
        require(set(m) == {"id", "rule_id", "fact_id", "revision", "source", "dependency_paths",
                           "predicate", "check_id", "issue_number", "generation", "invalidated_at"})
        require(ident(m["id"], "machine-rule") and isinstance(m["rule_id"], str)
                and m["rule_id"] in rules and isinstance(m["fact_id"], str) and m["fact_id"] in facts)
        fact = facts[m["fact_id"]]
        require(rules[m["rule_id"]]["fact_id"] == m["fact_id"] and m["revision"] == fact["revision"]
                and m["source"] == fact["source"] and invalidation(m["invalidated_at"]))
        try:
            require(business_rules._paths(m["dependency_paths"], "dependency_paths") == m["dependency_paths"])
            require(business_rules._predicate(m["predicate"]) == m["predicate"])
        except (ValueError, UnicodeError) as exc:
            raise KnowledgeError("catalog machine rule is invalid") from exc
        require(isinstance(m["check_id"], str) and bool(re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", m["check_id"]))
                and type(m["issue_number"]) is int and 1 <= m["issue_number"] <= 2_147_483_647
                and type(m["generation"]) is int and m["generation"] >= 1)
    return value["revision"]


def _catalog_can_replace(old: dict[str, Any], new: dict[str, Any]) -> bool:
    if old["system_sha256"] != new["system_sha256"]:
        return False
    for key in ("facts", "rules", "machine_rules"):
        current = {item["id"]: item for item in new[key]}
        for item in old[key]:
            replacement = current.get(item["id"])
            if replacement is None:
                return False
            a, b = dict(item), dict(replacement)
            before, after = a.pop("invalidated_at"), b.pop("invalidated_at")
            if a != b or (before is not None and before != after):
                return False
    return True


def _merge_catalog_baseline(old: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    """Retain published history as metadata only. Never populate the approval store."""
    if old["system_sha256"] != candidate["system_sha256"]:
        raise KnowledgeError("catalog belongs to another system")
    merged = dict(candidate)
    for key in ("facts", "rules", "machine_rules"):
        records = {item["id"]: dict(item) for item in old[key]}
        for item in candidate[key]:
            prior = records.get(item["id"])
            if prior is not None:
                a, b = dict(prior), dict(item)
                before, after = a.pop("invalidated_at"), b.pop("invalidated_at")
                if a != b or (before is not None and after is not None and before != after):
                    raise KnowledgeError("catalog contains conflicting history")
                if before is not None:
                    continue
            records[item["id"]] = dict(item)
        merged[key] = sorted(records.values(), key=lambda item: item["id"])
    _validate_catalog(merged)
    return merged


def materialize_knowledge(repo: Repository, *, system: str) -> str:
    """Stage a projection of local approvals. Git catalogs never confer approval."""
    relative = _catalog_path(system)
    from . import business_rules

    def ancestor(revision: str) -> bool:
        _revision(repo, revision)
        return sources.git_run(repo.root, "merge-base", "--is-ancestor", revision, repo.revision,
                               check=False).returncode == 0

    def included(origin: str, invalidated_at: str | None) -> bool:
        if not ancestor(origin):
            return False
        if invalidated_at is not None and not ancestor(invalidated_at):
            raise KnowledgeError("knowledge invalidation belongs to another branch")
        return True

    directory = _private_knowledge_dir(repo)
    facts, rules, machines = [], [], []
    for f in _read_records(directory / "facts.json", "facts"):
        if f["system"] == system and included(f["revision"], f["invalidated_at"]):
            facts.append({"id": f["id"], "revision": f["revision"], "invalidated_at": f["invalidated_at"],
                          "source": {"path": f["path"], "blob": f["blob"], "start_line": f["start_line"],
                                     "end_line": f["end_line"], "sha256": f["evidence_sha256"]}})
    for r in _read_records(directory / "rules.json", "rules"):
        if r["system"] == system and included(r["origin_revision"], r["invalidated_at"]):
            rules.append({"id": r["id"], "fact_id": r["fact_id"], "revision": r["origin_revision"],
                          "invalidated_at": r["invalidated_at"]})
    for m in business_rules._read_bindings(repo):
        if m["system"] == system and included(m["revision"], m["invalidated_at"]):
            machines.append({"id": m["id"], "rule_id": m["rule_id"], "fact_id": m["fact_id"],
                             "revision": m["revision"], "source": dict(m["origin"]),
                             "dependency_paths": list(m["dependency_paths"]), "predicate": dict(m["predicate"]),
                             "check_id": m["acceptance"]["check_id"], "issue_number": m["scope"]["issue_number"],
                             "generation": m["generation"], "invalidated_at": m["invalidated_at"]})
    system_sha256 = hashlib.sha256(system.encode("ascii")).hexdigest()
    candidate = {"schema_version": 1, "system_sha256": system_sha256, "revision": repo.revision,
                 "facts": sorted(facts, key=lambda i: i["id"]), "rules": sorted(rules, key=lambda i: i["id"]),
                 "machine_rules": sorted(machines, key=lambda i: i["id"])}
    _validate_catalog(candidate)
    if not facts and not rules and not machines:
        raise KnowledgeError("no approved local knowledge to publish")

    def validate_existing(value: dict[str, Any]) -> str:
        revision = _validate_catalog(value)
        if value["system_sha256"] != system_sha256:
            raise KnowledgeError("catalog belongs to another system")
        return revision

    return publish_asset(repo.root, relative, candidate, validate_existing=validate_existing,
                         can_replace=_catalog_can_replace, merge_baseline=_merge_catalog_baseline)


def _emit(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m factory.knowledge")
    sub = parser.add_subparsers(dest="command", required=True)
    lines = sub.add_parser("lines", help="retrieve an exact pinned line range")
    lines.add_argument("--repo", required=True); lines.add_argument("--revision", required=True)
    lines.add_argument("--path", required=True); lines.add_argument("--start", type=int, required=True)
    lines.add_argument("--end", type=int, required=True); lines.add_argument("--blob")
    symbols = sub.add_parser("symbols", help="export versioned static Python definitions and references")
    symbols.add_argument("--repo", required=True); symbols.add_argument("--revision", required=True)
    symbols.add_argument("--cache-dir", type=Path)
    symbol = sub.add_parser("symbol", help="retrieve one unambiguous symbol with pinned source evidence")
    symbol.add_argument("--repo", required=True); symbol.add_argument("--revision", required=True)
    symbol.add_argument("--name", required=True); symbol.add_argument("--path")
    symbol.add_argument("--cache-dir", type=Path)
    graph = sub.add_parser("graph", help="build the pinned file and Python symbol graph")
    graph.add_argument("--repo", required=True); graph.add_argument("--revision", required=True)
    graph.add_argument("--cache-dir", type=Path)
    impact = sub.add_parser("impact", help="show reverse dependents and unexecuted test suggestions")
    impact.add_argument("--repo", required=True); impact.add_argument("--revision", required=True)
    impact.add_argument("--path", action="append", required=True); impact.add_argument("--depth", type=int, default=5)
    impact.add_argument("--cache-dir", type=Path)
    instructions = sub.add_parser("instructions", help="pin explicitly selected instruction files as data")
    instructions.add_argument("--repo", required=True); instructions.add_argument("--revision", required=True)
    instructions.add_argument("--select", action="append", required=True); instructions.add_argument("--affected", action="append", required=True)
    materialize = sub.add_parser("materialize", help="stage the informational catalog of approved local knowledge")
    materialize.add_argument("--repo", required=True); materialize.add_argument("--system", required=True)
    facts = sub.add_parser("facts", help="record or list reviewed system-scoped facts")
    facts_commands = facts.add_subparsers(dest="facts_command", required=True)
    add_fact_parser = facts_commands.add_parser("add")
    add_fact_parser.add_argument("--repo", required=True); add_fact_parser.add_argument("--system", required=True)
    add_fact_parser.add_argument("--revision", required=True); add_fact_parser.add_argument("--path", required=True)
    add_fact_parser.add_argument("--start", type=int, required=True); add_fact_parser.add_argument("--end", type=int, required=True)
    add_fact_parser.add_argument("--text", required=True); add_fact_parser.add_argument("--reviewer", required=True)
    add_fact_parser.add_argument("--approve", action="store_true", required=True)
    list_fact_parser = facts_commands.add_parser("list")
    list_fact_parser.add_argument("--repo", required=True); list_fact_parser.add_argument("--system", required=True)
    list_fact_parser.add_argument("--revision", required=True)
    rule_parser = sub.add_parser("rules", help="record a reviewed rule derived from an approved fact")
    rule_commands = rule_parser.add_subparsers(dest="rules_command", required=True)
    add_rule_parser = rule_commands.add_parser("add")
    add_rule_parser.add_argument("--repo", required=True); add_rule_parser.add_argument("--system", required=True)
    add_rule_parser.add_argument("--fact-id", required=True); add_rule_parser.add_argument("--text", required=True)
    add_rule_parser.add_argument("--reviewer", required=True); add_rule_parser.add_argument("--approve", action="store_true", required=True)
    invalidate = sub.add_parser("invalidate", help="mark a reviewed fact or rule stale with a traceable reason")
    invalidate.add_argument("--repo", required=True); invalidate.add_argument("--system", required=True)
    invalidate.add_argument("--id", required=True); invalidate.add_argument("--revision", required=True)
    invalidate.add_argument("--reviewer", required=True); invalidate.add_argument("--reason", required=True)
    machine = sub.add_parser("machine-rules", help="manage separately approved typed ticket rule bindings")
    machine_commands = machine.add_subparsers(dest="machine_rules_command", required=True)
    add_machine = machine_commands.add_parser("add", help="explicitly approve a typed machine rule binding")
    add_machine.add_argument("--repo", required=True); add_machine.add_argument("--revision", required=True)
    add_machine.add_argument("--issue-url", required=True); add_machine.add_argument("--issue-number", type=int, required=True)
    add_machine.add_argument("--system", required=True); add_machine.add_argument("--rule-id", required=True)
    add_machine.add_argument("--dependency-path", action="append", required=True)
    add_machine.add_argument("--limit-minor", type=int, required=True)
    add_machine.add_argument("--max-minor", type=int, default=2_147_483_647)
    add_machine.add_argument("--currency", required=True); add_machine.add_argument("--check-id", required=True)
    add_machine.add_argument("--recipe", type=Path, required=True); add_machine.add_argument("--reviewer", required=True)
    add_machine.add_argument("--approve", action="store_true", required=True)
    add_machine.add_argument("--reapprove", action="store_true")
    add_machine.add_argument("--legacy-text")
    list_machine = machine_commands.add_parser("list", help="resolve exact ticket machine rule plans")
    list_machine.add_argument("--repo", required=True); list_machine.add_argument("--revision", required=True)
    list_machine.add_argument("--issue-url", required=True); list_machine.add_argument("--issue-number", type=int, required=True)
    list_machine.add_argument("--allowed-path", action="append")
    impact_machine = machine_commands.add_parser("impact", help="inspect exact-ticket pinned diff impact, including stale bindings")
    impact_machine.add_argument("--repo", required=True); impact_machine.add_argument("--revision", required=True)
    impact_machine.add_argument("--issue-url", required=True); impact_machine.add_argument("--issue-number", type=int, required=True)
    invalidate_machine = machine_commands.add_parser("invalidate", help="invalidate one approved ticket binding")
    invalidate_machine.add_argument("--repo", required=True); invalidate_machine.add_argument("--revision", required=True)
    invalidate_machine.add_argument("--id", required=True); invalidate_machine.add_argument("--reviewer", required=True)
    invalidate_machine.add_argument("--reason", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        repo = Repository(args.repo)
        if args.command == "lines":
            result = source_range(repo, args.revision, args.path, args.start, args.end, expected_blob=args.blob)
        elif args.command == "symbols":
            analysis = sources.analyze(repo, args.revision)
            result = build_symbol_index(analysis, cache_dir=args.cache_dir)
        elif args.command == "symbol":
            analysis = sources.analyze(repo, args.revision)
            index = build_symbol_index(analysis, cache_dir=args.cache_dir)
            result = source_symbol(repo, args.revision, index, args.name, path=args.path)
        elif args.command == "graph":
            result = sources.build_graph(sources.analyze(repo, args.revision), cache_dir=args.cache_dir)
        elif args.command == "impact":
            graph = sources.build_graph(sources.analyze(repo, args.revision), cache_dir=args.cache_dir)
            result = impact_analysis(graph, args.path, max_depth=args.depth)
        elif args.command == "instructions":
            result = instruction_artifact(repo, args.revision, args.select, args.affected)
        elif args.command == "materialize":
            result = {"path": materialize_knowledge(repo, system=args.system)}
        elif args.command == "facts" and args.facts_command == "add":
            result = add_fact(repo, system=args.system, revision=args.revision, path=args.path,
                              start_line=args.start, end_line=args.end, text=args.text,
                              reviewer=args.reviewer, approved=args.approve)
        elif args.command == "facts" and args.facts_command == "list":
            result = list_knowledge(repo, system=args.system, revision=args.revision)
        elif args.command == "rules" and args.rules_command == "add":
            result = add_rule(repo, system=args.system, fact_id=args.fact_id, text=args.text,
                              reviewer=args.reviewer, approved=args.approve)
        elif args.command == "invalidate":
            result = invalidate_knowledge(repo, system=args.system, record_id=args.id,
                                          revision=args.revision, reviewer=args.reviewer, reason=args.reason)
        elif args.command == "machine-rules" and args.machine_rules_command == "add":
            from . import business_rules, preview
            recipe = preview.load_recipe(args.recipe, repo.root)
            result = business_rules.add(
                repo,
                issue={"url": args.issue_url, "number": args.issue_number},
                system=args.system,
                revision=args.revision,
                rule_id=args.rule_id,
                dependency_paths=args.dependency_path,
                predicate={
                    "op": "le", "metric": "amount_minor", "event_model": "single_refund",
                    "limit_minor": args.limit_minor, "min_minor": 0,
                    "max_minor": args.max_minor, "currency": args.currency,
                },
                recipe=recipe,
                check_id=args.check_id,
                reviewer=args.reviewer,
                approved=args.approve,
                legacy_text=args.legacy_text,
                reapprove=args.reapprove,
            )
        elif args.command == "machine-rules" and args.machine_rules_command == "list":
            from . import business_rules
            result = business_rules.resolve(
                repo,
                {"url": args.issue_url, "number": args.issue_number},
                args.revision,
                allowed_paths=args.allowed_path,
            )
        elif args.command == "machine-rules" and args.machine_rules_command == "impact":
            from . import business_rules
            result = business_rules.impact(
                repo, {"url": args.issue_url, "number": args.issue_number}, args.revision,
            )
        elif args.command == "machine-rules" and args.machine_rules_command == "invalidate":
            from . import business_rules
            result = business_rules.invalidate(
                repo, binding_id=args.id, revision=args.revision,
                reviewer=args.reviewer, reason=args.reason,
            )
        else:
            raise KnowledgeError("unsupported knowledge operation")
        _emit(result)
        return 0
    except (KnowledgeError, SourceError, OSError, ValueError) as exc:
        result = {"error": "knowledge_operation_failed", "reason": type(exc).__name__}
        if isinstance(exc, KnowledgeError):
            result["message"] = str(exc)
        _emit(result)
        return 1


_RUN_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
_OBJECT_ID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_EDGE_ID_RE = re.compile(r"edge:[0-9a-f]{24}\Z")


def _valid_graph_export_path(value: Any) -> bool:
    if (
        not isinstance(value, str)
        or len(value) > 4_096
        or not sources._safe_relative_path(value)
        or any(ord(char) < 32 for char in value)
    ):
        return False
    return all(not sources._windows_component_violations(part) for part in value.split("/"))


def _safe_graph_export(value: Any, run_id: str) -> dict[str, Any]:
    """Validate and project a reviewed graph to stable metadata-only JSON."""
    if not isinstance(value, dict) or not _RUN_ID_RE.fullmatch(run_id):
        raise ValueError("Factory returned invalid graph export data")

    graph_schema_version = value.get("schema_version")
    if graph_schema_version is None and "schema_version" not in value:
        graph_schema_version = 1
        expected_keys = {"revision", "nodes", "edges", "summary", "producer"}
    elif type(graph_schema_version) is int and graph_schema_version == 1:
        expected_keys = {"schema_version", "revision", "nodes", "edges", "summary", "producer"}
    elif type(graph_schema_version) is int and graph_schema_version in {
        2, sources.GRAPH_FILE_SCHEMA_VERSION, *sources.SYMBOL_GRAPH_VERSIONS
    }:
        expected_keys = {"schema_version", "revision", "nodes", "edges", "summary", "producer"}
        if graph_schema_version in sources.SYMBOL_GRAPH_VERSIONS:
            expected_keys.add("symbol_graph")
    else:
        raise ValueError("Factory returned an unsupported graph schema")
    if (
        set(value) != expected_keys
        or value.get("producer") != {"kind": "deterministic_source", "operation": "build_graph"}
    ):
        raise ValueError("Factory returned an invalid reviewed graph artifact")

    revision = value.get("revision")
    summary = value.get("summary")
    nodes = value.get("nodes")
    edges = value.get("edges")
    if not isinstance(revision, str) or not _OBJECT_ID_RE.fullmatch(revision):
        raise ValueError("Factory returned an invalid graph revision")
    expected_summary_keys = {"node_count", "edge_count", "omitted_edges"}
    if graph_schema_version in {sources.GRAPH_FILE_SCHEMA_VERSION, *sources.SYMBOL_GRAPH_VERSIONS}:
        expected_summary_keys.add("python_omissions")
    if graph_schema_version in sources.SYMBOL_GRAPH_VERSIONS:
        expected_summary_keys.add("python_symbols")
    if (
        not isinstance(summary, dict)
        or set(summary) != expected_summary_keys
        or not isinstance(nodes, list)
        or not isinstance(edges, list)
        or len(nodes) > sources.MAX_SOURCE_FILES
        or len(edges) > sources.MAX_GRAPH_EDGES
    ):
        raise ValueError("Factory returned invalid graph counts or collections")
    safe_summary: dict[str, Any] = {}
    for key in ("node_count", "edge_count", "omitted_edges"):
        count = summary.get(key)
        if type(count) is not int or not 0 <= count <= 2_147_483_647:
            raise ValueError("Factory returned invalid graph counts")
        safe_summary[key] = count
    if graph_schema_version in {sources.GRAPH_FILE_SCHEMA_VERSION, *sources.SYMBOL_GRAPH_VERSIONS}:
        omissions = summary.get("python_omissions")
        if (
            not isinstance(omissions, dict)
            or set(omissions) != {"total", "counts", "details", "details_truncated"}
            or type(omissions.get("total")) is not int
            or not 0 <= omissions["total"] <= 2_147_483_647
            or not isinstance(omissions.get("counts"), dict)
            or not isinstance(omissions.get("details"), list)
            or len(omissions["details"]) > sources.MAX_PYTHON_OMISSION_DETAILS
            or type(omissions.get("details_truncated")) is not int
            or omissions["details_truncated"] != max(0, omissions["total"] - len(omissions["details"]))
        ):
            raise ValueError("Factory returned invalid Python graph omissions")
        omission_counts: dict[str, int] = {}
        for reason, count in omissions["counts"].items():
            if (
                not isinstance(reason, str)
                or not re.fullmatch(r"python_[a-z_]{1,63}", reason)
                or type(count) is not int
                or not 0 <= count <= 2_147_483_647
            ):
                raise ValueError("Factory returned invalid Python graph omission counts")
            omission_counts[reason] = count
        if sum(omission_counts.values()) != omissions["total"]:
            raise ValueError("Factory Python graph omission counts do not reconcile")
        omission_details = []
        for item in omissions["details"]:
            if (
                not isinstance(item, dict)
                or set(item) != {"path", "reason"}
                or not _valid_graph_export_path(item.get("path"))
                or item.get("reason") not in omission_counts
            ):
                raise ValueError("Factory returned invalid Python graph omission detail")
            omission_details.append({"path": item["path"], "reason": item["reason"]})
        safe_summary["python_omissions"] = {
            "total": omissions["total"],
            "counts": dict(sorted(omission_counts.items())),
            "details": omission_details,
            "details_truncated": omissions["details_truncated"],
        }
    safe_symbol_graph = None
    if graph_schema_version in sources.SYMBOL_GRAPH_VERSIONS:
        try:
            safe_symbol_graph = validate_symbol_graph(value.get("symbol_graph"), revision)
        except KnowledgeError as exc:
            raise ValueError("Factory returned an invalid Python symbol graph") from exc
        raw_symbol_summary = summary.get("python_symbols")
        symbol_summary = safe_symbol_graph["summary"]
        expected_symbol_summary = {
            key: symbol_summary[key]
            for key in ("node_count", "edge_count", "definition_count", "reference_count")
        }
        if (
            not isinstance(raw_symbol_summary, dict)
            or set(raw_symbol_summary) != set(expected_symbol_summary) | {"omissions"}
            or any(raw_symbol_summary.get(key) != item for key, item in expected_symbol_summary.items())
            or raw_symbol_summary.get("omissions") != safe_symbol_graph["omissions"]
        ):
            raise ValueError("Factory Python symbol graph summary does not reconcile")
        safe_summary["python_symbols"] = {
            **expected_symbol_summary,
            "omissions": safe_symbol_graph["omissions"],
        }
    if safe_summary["node_count"] != len(nodes) or safe_summary["edge_count"] != len(edges):
        raise ValueError("Factory graph counts do not match the graph collections")

    node_ids: set[str] = set()
    node_paths: set[str] = set()
    safe_nodes: list[dict[str, Any]] = []
    required_node_keys = {"id", "kind", "path", "revision", "blob", "size", "excerpt"}
    for node in nodes:
        if not isinstance(node, dict) or set(node) != required_node_keys:
            raise ValueError("Factory returned an invalid graph node")
        path = node.get("path")
        node_id = node.get("id")
        blob = node.get("blob")
        size = node.get("size")
        excerpt = node.get("excerpt")
        if (
            not _valid_graph_export_path(path)
            or not isinstance(node_id, str)
            or node_id != "file:" + path
            or node.get("kind") != "file"
            or node.get("revision") != revision
            or not isinstance(blob, str)
            or not _OBJECT_ID_RE.fullmatch(blob)
            or type(size) is not int
            or not 0 <= size <= sources.MAX_BLOB_BYTES
            or not isinstance(excerpt, str)
            or len(excerpt) > sources.MAX_EXCERPT_CHARS
            or node_id in node_ids
            or path in node_paths
        ):
            raise ValueError("Factory returned an invalid graph node")
        node_ids.add(node_id)
        node_paths.add(path)
        safe_nodes.append(
            {"id": node_id, "kind": "file", "path": path, "blob": blob, "size": size}
        )

    safe_edges: list[dict[str, Any]] = []
    edge_ids: set[str] = set()
    expected_edge_keys = {"id", "kind", "source", "target", "revision", "evidence"}
    expected_evidence_keys = {"revision", "path", "line", "text"}
    if graph_schema_version in {2, sources.GRAPH_FILE_SCHEMA_VERSION, *sources.SYMBOL_GRAPH_VERSIONS}:
        expected_evidence_keys.add("provenance")
    for edge in edges:
        if not isinstance(edge, dict) or set(edge) != expected_edge_keys:
            raise ValueError("Factory returned an invalid graph edge")
        evidence = edge.get("evidence")
        if not isinstance(evidence, dict) or set(evidence) != expected_evidence_keys:
            raise ValueError("Factory returned invalid graph evidence")
        source_id = edge.get("source")
        target_id = edge.get("target")
        kind = edge.get("kind")
        evidence_path = evidence.get("path")
        line = evidence.get("line")
        text_value = evidence.get("text")
        if (
            not isinstance(edge.get("id"), str)
            or not _EDGE_ID_RE.fullmatch(edge["id"])
            or edge["id"] in edge_ids
            or not isinstance(kind, str)
            or kind not in {"imports", "tests", "documents"}
            or not isinstance(source_id, str)
            or not isinstance(target_id, str)
            or source_id not in node_ids
            or target_id not in node_ids
            or edge.get("revision") != revision
            or evidence.get("revision") != revision
            or not _valid_graph_export_path(evidence_path)
            or evidence_path != source_id.removeprefix("file:")
            or type(line) is not int
            or line < 1
            or not isinstance(text_value, str)
            or len(text_value) > 500
        ):
            raise ValueError("Factory returned an invalid graph edge")
        safe_evidence: dict[str, Any] = {"revision": revision, "path": evidence_path, "line": line}
        if graph_schema_version in {2, sources.GRAPH_FILE_SCHEMA_VERSION, *sources.SYMBOL_GRAPH_VERSIONS}:
            raw_provenance = evidence.get("provenance")
            provenance = sources.graph_provenance(raw_provenance)
            if provenance is None or set(raw_provenance) != {"classification", "method"}:
                raise ValueError("Factory returned invalid graph provenance")
            safe_evidence["provenance"] = provenance
        edge_ids.add(edge["id"])
        safe_edges.append(
            {
                "id": edge["id"],
                "kind": kind,
                "source": source_id,
                "target": target_id,
                "revision": revision,
                "evidence": safe_evidence,
            }
        )

    result = {
        "schema_version": 1,
        "graph_schema_version": graph_schema_version,
        "run_id": run_id,
        "revision": revision,
        "summary": safe_summary,
        "nodes": safe_nodes,
        "edges": safe_edges,
    }
    if safe_symbol_graph is not None:
        result["symbol_graph"] = safe_symbol_graph
    return result


class GraphPublicationError(KnowledgeError):
    """A bounded graph publication failure requiring operator attention."""


_publication_condition = threading.Condition()
_publication_queues: dict[tuple[int, int], list[object]] = {}


def _reset_publication_queues() -> None:
    global _publication_condition, _publication_queues
    _publication_condition = threading.Condition()
    _publication_queues = {}


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_publication_queues)


def _publication_turn(root_fd: int, deadline: float) -> tuple[tuple[int, int], object]:
    info = os.fstat(root_fd)
    key = (info.st_dev, info.st_ino)
    ticket = object()
    with _publication_condition:
        queue = _publication_queues.setdefault(key, [])
        queue.append(ticket)
        try:
            while queue[0] is not ticket:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise GraphPublicationError("Another publisher is still active")
                _publication_condition.wait(remaining)
            if time.monotonic() >= deadline:
                raise GraphPublicationError("Another publisher is still active")
        except BaseException:
            queue.remove(ticket)
            if not queue:
                del _publication_queues[key]
            _publication_condition.notify_all()
            raise
    return key, ticket


def _release_publication_turn(turn: tuple[tuple[int, int], object]) -> None:
    key, ticket = turn
    with _publication_condition:
        queue = _publication_queues.get(key)
        # A forked child has a fresh queue and cannot release its parent's ticket.
        if queue is None or ticket not in queue:
            return
        queue.remove(ticket)
        if not queue:
            del _publication_queues[key]
        _publication_condition.notify_all()


_GRAPH_PATH = "codekb/graphs/graph.json"
_MAX_GRAPH_BYTES = 128 * 1024 * 1024


def _history_projection(graph: dict[str, Any], run_id: str) -> dict[str, Any]:
    """Project reviewed evidence into a revision independent Git representation."""
    result = _safe_graph_export(graph, run_id)
    result.pop("run_id")

    def strip_revision(value: Any) -> None:
        if isinstance(value, dict):
            value.pop("revision", None)
            for child in value.values():
                strip_revision(child)
        elif isinstance(value, list):
            for child in value:
                strip_revision(child)

    revision = result.pop("revision")
    strip_revision(result)
    result["revision"] = revision
    for collection, prefix in ((result, "edge:"), (result.get("symbol_graph"), "symbol-edge:")):
        if collection is None:
            continue
        for edge in collection["edges"]:
            evidence = edge["evidence"]
            identity = [edge["kind"], edge["source"], edge["target"], evidence["path"], evidence["line"]]
            edge["id"] = prefix + hashlib.sha256(_canonical(identity)).hexdigest()[:24]
        collection["edges"].sort(key=lambda e: (e["source"], e["target"], e["kind"], e["evidence"]["line"]))
    return result


def _history_bytes(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _read_history(data: bytes) -> dict[str, Any]:
    """Accept only canonical projections that round trip through the export validator."""
    try:
        if len(data) > _MAX_GRAPH_BYTES:
            raise ValueError()
        value = json.loads(data)
        revision = value["revision"]
        raw = json.loads(data)
        version = raw.pop("graph_schema_version")
        raw.pop("schema_version")
        raw["schema_version"] = version
        raw["producer"] = {"kind": "deterministic_source", "operation": "build_graph"}
        for node in raw["nodes"]:
            node.update(revision=revision, excerpt="")
        for edge in raw["edges"]:
            edge["revision"] = revision
            edge["evidence"].update(revision=revision, text="")
        symbols = raw.get("symbol_graph")
        if symbols is not None:
            symbols["revision"] = revision
            for node in symbols["nodes"]:
                node["revision"] = revision
            for edge in symbols["edges"]:
                edge["revision"] = revision
                edge["evidence"]["revision"] = revision
        projected = _history_projection(raw, "0" * 32)
        if _history_bytes(projected) != data:
            raise ValueError()
        return value
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError, RecursionError) as exc:
        raise GraphPublicationError("Existing graph is not a valid factory history projection") from exc


def read_committed_asset(repo: Repository, path: str) -> bytes | None:
    """Return one published asset from the pinned commit, or None when it holds none.

    A commit made before the storage layout changed holds it at its old path.
    """
    from . import storage

    if not sources.is_generated_asset_path(path):
        raise KnowledgeError("Unsupported asset path")

    def listed(name: str) -> bytes:
        return sources.git_run(repo.root, "--literal-pathspecs", "ls-tree", "-z", repo.revision, "--", name).stdout

    tree = listed(path)
    old = storage.legacy_path(path)
    if not tree and old is not None:
        path, tree = old, listed(old)
    if not tree:
        return None
    records = tree.split(b"\0")
    if len(records) != 2 or records[1]:
        raise KnowledgeError("Committed asset is ambiguous")
    metadata, separator, name = records[0].partition(b"\t")
    fields = metadata.decode("ascii", "strict").split()
    if (not separator or name != path.encode("ascii") or len(fields) != 3
        or fields[:2] != ["100644", "blob"] or not _OBJECT_ID_RE.fullmatch(fields[2])):
        raise KnowledgeError("Committed asset is not a regular file")
    size = int(sources.git_run(repo.root, "cat-file", "-s", fields[2]).stdout)
    if not 0 < size <= _MAX_GRAPH_BYTES:
        raise KnowledgeError("Committed asset exceeds the size limit")
    data = sources.git_run(repo.root, "cat-file", "blob", fields[2]).stdout
    if len(data) != size:
        raise KnowledgeError("Committed asset size changed")
    return data


def materialize_graph(root: Path, run_id: str, graph: dict[str, Any]) -> str:
    candidate = _history_projection(graph, run_id)

    def validate(value: dict[str, Any]) -> str:
        return _read_history(_history_bytes(value))["revision"]

    return publish_asset(root, _GRAPH_PATH, candidate, validate_existing=validate)


def require_publication_support() -> None:
    """Publication needs directory handles and advisory locks that Windows lacks."""
    if os.name != "posix" or not all(hasattr(os, name) for name in ("O_NOFOLLOW", "O_DIRECTORY")):
        raise sources.UnsupportedPlatformError("Saving files to the repository requires macOS or Linux")


def publish_asset(
    root: Path, relative: str, candidate: dict[str, Any], *,
    validate_existing: Callable[[dict[str, Any]], str],
    can_replace: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
    merge_baseline: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
    skip_if: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
    check_baseline: Callable[[dict[str, Any] | None, str], None] | None = None,
) -> str:
    """Publish canonical reviewed metadata and stage only its reserved path."""
    require_publication_support()
    import fcntl
    import shutil

    from . import storage

    if not relative.startswith("codekb/") or not sources.is_generated_asset_path(relative):
        raise GraphPublicationError("Unsupported publication path")
    try:
        storage.require_current_at(root)
    except storage.StorageError as exc:
        raise GraphPublicationError(str(exc)) from exc
    payload = _history_bytes(candidate)
    if len(payload) > _MAX_GRAPH_BYTES:
        raise GraphPublicationError("Publication exceeds the size limit")
    revision = validate_existing(candidate)
    if not isinstance(revision, str) or not _OID_RE.fullmatch(revision):
        raise GraphPublicationError("Invalid publication revision")

    def git(*args: str, **kwargs: Any) -> Any:
        return sources.git_run(root, "-c", "core.hooksPath=/dev/null", *args, **kwargs)

    def key(name: str) -> str:
        return unicodedata.normalize("NFC", name).casefold()

    def git_paths(names: tuple[str, ...]) -> dict[str, Path]:
        # Git emits one raw path per line. Reject ambiguous output, including
        # paths containing line breaks, before using any of the results.
        args = tuple(arg for name in names for arg in ("--git-path", name))
        raw = git("rev-parse", "--path-format=absolute", *args).stdout
        try:
            lines = raw.decode("utf-8", "strict").split("\n")
            if len(lines) != len(names) + 1 or lines[-1] != "":
                raise ValueError()
            paths = {}
            for name, line in zip(names, lines):
                path = Path(line)
                if (not path.is_absolute() or any(ord(c) < 32 for c in line)
                        or path.name != name):
                    raise ValueError()
                paths[name] = path
            return paths
        except (UnicodeError, ValueError):
            raise GraphPublicationError("Git returned unsafe administrative paths") from None

    def ancestor(older: str, newer: str) -> bool:
        # Callers have already established that the identical commit exists.
        return older == newer or git("merge-base", "--is-ancestor", older, newer, check=False).returncode == 0

    def decode(data: bytes) -> dict[str, Any]:
        try:
            if len(data) > _MAX_GRAPH_BYTES:
                raise ValueError()
            value = json.loads(data)
            if not isinstance(value, dict) or _history_bytes(value) != data:
                raise ValueError()
            return value
        except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
            raise GraphPublicationError("Existing publication is not canonical JSON") from exc

    def checked(fd: int, name: str) -> None:
        if any(key(entry) == key(name) and entry != name for entry in os.listdir(fd)):
            raise GraphPublicationError("Publication conflicts with a filesystem name")

    descriptors: list[int] = []
    lock_path = None
    lock_owned = False
    turn = None
    root_locked = False
    owner_pid = os.getpid()
    active_error = None
    try:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        descriptors.append(root_fd)
        deadline = time.monotonic() + 10
        turn = _publication_turn(root_fd, deadline)
        while True:
            try:
                fcntl.flock(root_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                root_locked = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise GraphPublicationError("Another publisher is still active") from None
                time.sleep(0.05)

        parts = relative.split("/")
        fd = root_fd
        for name in parts[:-1]:
            checked(fd, name)
            try:
                os.mkdir(name, mode=0o755, dir_fd=fd)
            except FileExistsError:
                pass
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            descriptors.append(fd)
        filename = parts[-1]
        checked(fd, filename)

        operations = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge",
                      "rebase-apply", "sequencer")
        admin_paths = git_paths(("index", *operations))
        index_path = admin_paths["index"]
        lock_path = Path(str(index_path) + ".lock")
        lock_fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        lock_owned = True
        os.close(lock_fd)
        if not index_path.is_file() or index_path.is_symlink():
            raise GraphPublicationError("Git index is missing or unsafe")
        with index_path.open("rb") as src, lock_path.open("wb") as dst:
            shutil.copyfileobj(src, dst)

        for operation in operations:
            if admin_paths[operation].exists():
                raise GraphPublicationError("Finish the active Git operation before publication")
        head = git("rev-parse", "--verify", "HEAD^{commit}").stdout.decode().strip()
        if not ancestor(revision, head):
            raise GraphPublicationError("Publication revision is not an ancestor of HEAD")
        if git("rev-parse", "--shared-index-path").stdout.strip():
            raise GraphPublicationError("Publication does not support a split index")
        flags = git("ls-files", "--debug", "-z").stdout
        if any(int(flag, 16) for flag in re.findall(rb"\tflags: ([0-9a-fA-F]+)\n", flags)):
            raise GraphPublicationError("Git index contains special flags")

        index_blob = None
        for record in filter(None, git("ls-files", "--stage", "-z").stdout.split(b"\0")):
            metadata, sep, raw_name = record.partition(b"\t")
            fields = metadata.decode("ascii").split()
            if not sep or len(fields) != 3 or fields[2] != "0":
                raise GraphPublicationError("Git index contains unmerged or invalid entries")
            name = raw_name.decode("utf-8", "strict")
            for actual, expected in zip(name.split("/"), parts):
                if key(actual) != key(expected):
                    break
                if actual != expected:
                    raise GraphPublicationError("Publication conflicts with an index name")
            if name != relative:
                if relative.startswith(name + "/") or name.startswith(relative + "/"):
                    raise GraphPublicationError("Publication conflicts with an index entry")
                continue
            if fields[0] != "100644" or index_blob is not None:
                raise GraphPublicationError("Publication index entry is unsafe")
            index_blob = git("cat-file", "blob", fields[1]).stdout

        head_blob = None
        head_name = relative
        tree = git("--literal-pathspecs", "ls-tree", "-z", head, "--", head_name).stdout
        if not tree:
            # Until a migration is committed, HEAD holds the publication at its old path.
            head_name = storage.legacy_path(relative)
            tree = git("--literal-pathspecs", "ls-tree", "-z", head, "--", head_name).stdout
        if tree:
            meta, sep, path = tree.rstrip(b"\0").partition(b"\t")
            fields = meta.decode("ascii").split()
            if not sep or path.decode() != head_name or len(fields) != 3 or fields[:2] != ["100644", "blob"]:
                raise GraphPublicationError("Publication HEAD entry is unsafe")
            head_blob = git("cat-file", "blob", fields[2]).stdout

        def read_work() -> bytes | None:
            checked(fd, filename)
            try:
                file_fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            except FileNotFoundError:
                return None
            with os.fdopen(file_fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o111 or info.st_size > _MAX_GRAPH_BYTES:
                    raise GraphPublicationError("Publication working file is unsafe")
                return stream.read(_MAX_GRAPH_BYTES + 1)

        work_blob = read_work()
        receipt_dir = index_path.parent / "dark-factory-publications"
        try:
            os.mkdir(receipt_dir, 0o700)
        except FileExistsError:
            pass
        receipt_fd = os.open(receipt_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        descriptors.append(receipt_fd)
        receipt_name = hashlib.sha256(relative.encode()).hexdigest()
        receipt = None
        try:
            receipt_file = os.open(receipt_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=receipt_fd)
        except FileNotFoundError:
            pass
        else:
            with os.fdopen(receipt_file, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise GraphPublicationError("Publication receipt is unsafe")
                receipt = stream.read(65)

        old = decode(head_blob) if head_blob is not None else None
        if old is not None:
            old_revision = validate_existing(old)
            if not ancestor(old_revision, revision):
                if skip_if is None or not skip_if(old, candidate):
                    raise GraphPublicationError("Publication revision is older or has diverged")
        # This comes before the staged bytes are judged: a retry in a clone has
        # to compare them with the merged payload that was staged.
        # A clone has no local receipt. Remember only its committed informational
        # baseline so subsequent publications cannot hide loss of local approvals.
        baseline_name = receipt_name + ".baseline"
        baseline_to_save = None
        if merge_baseline is not None and old is not None:
            baseline = None
            try:
                baseline_fd = os.open(baseline_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                      dir_fd=receipt_fd)
            except FileNotFoundError:
                if receipt is None and index_blob == head_blob:
                    baseline = old
                    baseline_to_save = _history_bytes(old)
            else:
                with os.fdopen(baseline_fd, "rb") as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        raise GraphPublicationError("Publication baseline is unsafe")
                    baseline = decode(stream.read(_MAX_GRAPH_BYTES + 1))
                validate_existing(baseline)
                if can_replace is None or not can_replace(baseline, old):
                    raise GraphPublicationError("Publication baseline has diverged")
            if baseline is not None:
                candidate = merge_baseline(baseline, candidate)
                if validate_existing(candidate) != revision:
                    raise GraphPublicationError("Merged publication revision is invalid")
                payload = _history_bytes(candidate)
                if len(payload) > _MAX_GRAPH_BYTES:
                    raise GraphPublicationError("Publication exceeds the size limit")
        staged = decode(index_blob) if index_blob is not None else None
        if staged is not None:
            validate_existing(staged)
        proven = index_blob is not None and receipt == hashlib.sha256(index_blob).hexdigest().encode()
        if index_blob != head_blob and index_blob != payload and not proven:
            raise GraphPublicationError("Publication has unrecognized staged changes")
        if work_blob != index_blob and not (index_blob == head_blob and work_blob == payload):
            raise GraphPublicationError("Publication has working changes or was deleted")

        previous = staged if index_blob != head_blob and proven else old
        if check_baseline is not None:
            check_baseline(previous, head)
        skip = False
        if previous is not None:
            previous_revision = validate_existing(previous)
            if not ancestor(previous_revision, head):
                raise GraphPublicationError("Existing publication does not belong to this branch")
            if old is not None and not ancestor(validate_existing(old), previous_revision):
                raise GraphPublicationError("Staged publication has diverged from HEAD")
            if skip_if is not None and skip_if(previous, candidate):
                # A superseded checkpoint may come from either direction on the
                # same history. Divergent histories must still fail closed.
                skip = (
                    ancestor(revision, previous_revision) or ancestor(previous_revision, revision)
                )
            if not skip and not ancestor(previous_revision, revision):
                raise GraphPublicationError("Publication revision is older or has diverged")
            if skip:
                pass
            else:
                a, b = dict(previous), dict(candidate)
                a.pop("revision", None)
                b.pop("revision", None)
                if a == b:
                    payload = _history_bytes(previous)
                elif can_replace is not None and not can_replace(previous, candidate):
                    raise GraphPublicationError("Publication update is not permitted")

        ignored = git("check-ignore", "--no-index", "-q", "--", relative, check=False).returncode
        if ignored != 1:
            raise GraphPublicationError("Publication path is ignored or ignore rules cannot be verified")

        def recheck(expected: bytes | None) -> None:
            if read_work() != expected:
                raise GraphPublicationError("Publication changed concurrently")
            if git("rev-parse", "--verify", "HEAD^{commit}").stdout.decode().strip() != head:
                raise GraphPublicationError("HEAD changed concurrently")

        def write_work(data: bytes) -> None:
            temp = ".graph-tmp-" + os.urandom(16).hex()
            temp_fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=fd)
            try:
                with os.fdopen(temp_fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp, filename, src_dir_fd=fd, dst_dir_fd=fd)
            finally:
                try:
                    os.unlink(temp, dir_fd=fd)
                except FileNotFoundError:
                    pass

        def save_metadata(name: str, data: bytes) -> None:
            temp = ".metadata-" + os.urandom(16).hex()
            temp_fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=receipt_fd)
            try:
                with os.fdopen(temp_fd, "wb") as stream:
                    stream.write(data)
                os.replace(temp, name, src_dir_fd=receipt_fd, dst_dir_fd=receipt_fd)
            finally:
                try:
                    os.unlink(temp, dir_fd=receipt_fd)
                except FileNotFoundError:
                    pass

        if skip:
            recheck(work_blob)
            return relative

        if index_blob == payload and work_blob == payload:
            recheck(payload)
            if index_blob != head_blob and not proven:
                # An earlier publication staged these bytes and then failed to
                # save its receipt. Without it the next update would be refused.
                save_metadata(receipt_name, hashlib.sha256(payload).hexdigest().encode())
            return relative

        oid = git("hash-object", "-w", "--no-filters", "--stdin", input_data=payload).stdout.decode("ascii").strip()
        if not _OID_RE.fullmatch(oid):
            raise GraphPublicationError("Git returned an invalid object")
        if index_blob != payload:
            git("update-index", "--add", "--cacheinfo", "100644", oid, relative, index_file=lock_path)
        recheck(work_blob)
        if work_blob != payload:
            write_work(payload)
        try:
            recheck(payload)
            if index_blob != payload:
                # Save the committed baseline before the index changes: a retry
                # could no longer tell it apart from the staged publication.
                if baseline_to_save is not None:
                    save_metadata(baseline_name, baseline_to_save)
                try:
                    os.replace(lock_path, index_path)
                    lock_owned = False
                except BaseException:
                    # Nothing was published, so nothing may be remembered.
                    if baseline_to_save is not None and lock_path.exists():
                        os.unlink(baseline_name, dir_fd=receipt_fd)
                    raise
        except (OSError, GraphPublicationError):
            if work_blob != payload and read_work() == payload:
                if work_blob is None:
                    os.unlink(filename, dir_fd=fd)
                else:
                    write_work(work_blob)
            raise

        save_metadata(receipt_name, hashlib.sha256(payload).hexdigest().encode())
        return relative
    except (OSError, UnicodeError, NotImplementedError, SourceError) as exc:
        active_error = GraphPublicationError("Publication failed; check Git locks and path conflicts")
        raise active_error from exc
    except BaseException as exc:
        active_error = exc
        raise
    finally:
        cleanup_error = None

        def cleanup(function: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
            nonlocal cleanup_error
            try:
                function(*args, **kwargs)
            except BaseException as exc:
                if cleanup_error is None:
                    cleanup_error = exc

        if lock_owned and lock_path is not None and os.getpid() == owner_pid:
            cleanup(lock_path.unlink, missing_ok=True)
        for descriptor in reversed(descriptors):
            if root_locked and descriptor == root_fd and os.getpid() == owner_pid:
                cleanup(fcntl.flock, descriptor, fcntl.LOCK_UN)
            cleanup(os.close, descriptor)
        if turn is not None:
            cleanup(_release_publication_turn, turn)
        if cleanup_error is not None:
            if active_error is None:
                raise cleanup_error
            active_error.add_note("Publication cleanup failed: " + type(cleanup_error).__name__)


if __name__ == "__main__":
    from factory import check_python

    check_python()
    raise SystemExit(main())
