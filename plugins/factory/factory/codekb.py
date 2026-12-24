"""Nine evidence-bound documents that explain one repository (its CodeKB).

This module checks a candidate, renders it, tells whether the saved documents
still describe HEAD, and replaces all nine documents together. It never calls a
model. A candidate and the source that it cites are data, never instructions.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import time
import unicodedata
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import knowledge, sources

SCHEMA_VERSION = 1
DIRECTORY = sources.CODEKB_DIRECTORY
MANIFEST_DOCUMENT = "reverse-engineering-timestamp.md"
LANGUAGES = ("ja", "en")

MAX_TEXT_CHARS = 2_000
MAX_DIAGRAM_CHARS = 8_000
MAX_SECTION_ITEMS = 500
MAX_ITEM_EVIDENCE = 20
MAX_EVIDENCE = 5_000
MAX_SEARCHED = 200
MAX_COVERAGE_ENTRIES = 2_000
MAX_DOCUMENT_BYTES = 4 * 1024 * 1024

# document -> (titles, {section: (headings, extra item fields, needs a diagram)})
_LAYOUT: dict[str, tuple[tuple[str, str], dict[str, tuple[tuple[str, str], frozenset[str], bool]]]] = {
    "business-overview.md": (("業務概要", "Business overview"), {
        "domain": (("業務領域", "Business domain"), frozenset(), False),
        "purpose": (("目的", "Purpose"), frozenset(), False),
        "capabilities": (("主な機能", "Key functionality"), frozenset({"name"}), False),
    }),
    "architecture.md": (("アーキテクチャ", "Architecture"), {
        "overview": (("構成", "System overview"), frozenset(), False),
        "components": (("コンポーネントの関係", "Component relationships"), frozenset({"diagram"}), True),
        "data_flow": (("データの流れ", "Data flow"), frozenset({"diagram"}), False),
        "interactions": (("主な業務処理の流れ", "Interaction diagrams"), frozenset({"diagram"}), True),
    }),
    "code-structure.md": (("コード構造", "Code structure"), {
        "modules": (("パッケージとモジュール", "Packages and modules"), frozenset({"name"}), False),
        "files": (("ファイルの分類", "File classification"), frozenset({"name"}), False),
        "patterns": (("実装パターン", "Code patterns"), frozenset({"name"}), False),
    }),
    "api-documentation.md": (("API", "API documentation"), {
        "external": (("外部API", "External APIs"), frozenset({"name"}), False),
        "internal": (("内部API", "Internal APIs"), frozenset({"name"}), False),
        "endpoints": (("エンドポイント", "Endpoints"), frozenset({"name"}), False),
        "contracts": (("契約", "Contracts"), frozenset({"name"}), False),
    }),
    "component-inventory.md": (("コンポーネント一覧", "Component inventory"), {
        "components": (("コンポーネント", "Components"), frozenset({"name", "depends_on"}), False),
    }),
    "technology-stack.md": (("技術スタック", "Technology stack"), {
        "languages": (("言語", "Languages"), frozenset({"name", "version"}), False),
        "frameworks": (("フレームワーク", "Frameworks"), frozenset({"name", "version"}), False),
        "libraries": (("ライブラリ", "Libraries"), frozenset({"name", "version"}), False),
    }),
    "dependencies.md": (("依存関係", "Dependencies"), {
        "external": (("外部依存", "External dependencies"), frozenset({"name", "version"}), False),
        "internal": (("パッケージ間の依存", "Internal dependencies"), frozenset({"name"}), False),
    }),
    "code-quality-assessment.md": (("品質評価", "Code quality assessment"), {
        "tests": (("テスト", "Tests"), frozenset(), False),
        "lint": (("lint", "Linting"), frozenset(), False),
        "ci": (("CI/CD", "CI/CD"), frozenset(), False),
        "documentation": (("文書", "Documentation"), frozenset(), False),
        "debt": (("技術的負債", "Technical debt"), frozenset(), False),
    }),
}
# These extra fields must be present, even when their value is null or empty.
_REQUIRED_FIELDS = frozenset({"name", "version", "depends_on"})
DOCUMENTS = (*_LAYOUT, MANIFEST_DOCUMENT)

_WORDS = {
    "inferred": ("推定", "inferred"),
    "evidence": ("根拠", "evidence"),
    "depends_on": ("依存先", "depends on"),
    "nothing": ("なし", "none"),
    "no_version": ("版は不明", "version unknown"),
    "not_found": ("該当なし", "Nothing found"),
    "searched": ("確認した範囲", "searched"),
}
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_CREATED_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z")
_CODE_SPAN_RE = re.compile(r"(`[^`]+`)")
_MARKDOWN_RE = re.compile(r"([\\`*_\[\]<>|#~$&!])")
# These checks reject obvious unsafe content. They do not replace review.
_INSTRUCTION_RE = re.compile(
    r"(?:ignore|disregard) (?:all |the |any )*(?:previous|prior|above) instructions|"
    r"以前の指示(?:を|は)無視|これまでの指示(?:を|は)無視",
    re.I,
)
_DIAGRAM_START_RE = re.compile(r"(?:flowchart|graph) (?:TB|TD|BT|RL|LR)\s*\n|sequenceDiagram\s*\n")
_DIAGRAM_UNSAFE_RE = re.compile(
    r"```|~~~|%%\{|@\{|//|[\\&#]|url\s*\(|javascript:|<(?!br\s*/?>|[-=<.])|"
    r"(?:^|[\n;])\s*(?:click|links?|properties|style|classDef|linkStyle)\b", re.I
)
# Files left out for these reasons hold no source text that could be explained.
_NOT_SOURCE = frozenset({"binary", "non_regular_file"})


class CodeKBError(ValueError):
    """A refused candidate or save. The message never quotes the candidate."""

    def __init__(self, reason_code: str, where: str = ""):
        super().__init__(f"{where}: {reason_code}" if where else reason_code)
        self.reason_code = reason_code
        self.where = where


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- source snapshot -------------------------------------------------------


def _tree(repo: sources.Repository, revision: str) -> dict[str, tuple[str, str]]:
    """Return {path: (mode, object)} for the source of a commit, and nothing generated."""
    raw = sources.git_run(repo.root, "ls-tree", "-r", "-z", "--full-tree", revision).stdout
    result = {}
    for record in filter(None, raw.split(b"\0")):
        metadata, _, raw_path = record.partition(b"\t")
        path = raw_path.decode("utf-8", "surrogateescape")
        mode, _, oid = metadata.decode("ascii").split()
        if not sources.is_generated_asset_path(path):
            result[path] = (mode, oid)
    return result


def _fingerprint(tree: dict[str, tuple[str, str]]) -> str:
    digest = hashlib.sha256(b"codekb-source-1\0")
    for path in sorted(tree):
        mode, oid = tree[path]
        digest.update(f"{mode} {oid} {path}".encode("utf-8", "surrogateescape") + b"\0")
    return digest.hexdigest()


def _head(repo: sources.Repository) -> str:
    return sources.git_run(repo.root, "rev-parse", "--verify", "HEAD^{commit}").stdout.decode("ascii").strip()


def _range_sha256(lines: list[str], start: int, end: int) -> tuple[str, str] | None:
    if not 1 <= start <= end <= len(lines):
        return None
    text = "".join(lines[start - 1:end])
    return text, _sha256(text.encode("utf-8"))


class _Blobs:
    def __init__(self, repo: sources.Repository):
        self._root = repo.root
        self._cache: dict[str, list[str]] = {}

    def lines(self, oid: str) -> list[str]:
        """Split at LF only, as Git does. knowledge.source_range counts more line ends."""
        if oid not in self._cache:
            text = sources.git_run(self._root, "cat-file", "blob", oid).stdout.decode("utf-8")
            self._cache[oid] = re.findall(r"[^\n]*\n|[^\n]+", text)
        return self._cache[oid]


# --- candidate checks ------------------------------------------------------


def _object(value: Any, fields: set[str] | frozenset[str], where: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != set(fields):
        raise CodeKBError("invalid_fields", where)
    return value


def _list(value: Any, limit: int, where: str) -> list[Any]:
    if not isinstance(value, list) or len(value) > limit:
        raise CodeKBError("invalid_list", where)
    return value


def _safe_text(value: Any, limit: int, where: str, *, lines: bool = False) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise CodeKBError("invalid_text", where)
    allowed = "\n" if lines else ""
    if any(c not in allowed and unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in value):
        raise CodeKBError("invalid_text", where)
    if sources._contains_obvious_secret(value):
        raise CodeKBError("secret_like_text", where)
    if _INSTRUCTION_RE.search(value):
        raise CodeKBError("instruction_like_text", where)
    return value.strip()


def _diagram(value: Any, where: str) -> str:
    text = _safe_text(value, MAX_DIAGRAM_CHARS, where, lines=True)
    if not _DIAGRAM_START_RE.match(text) or _DIAGRAM_UNSAFE_RE.search(text):
        raise CodeKBError("unsupported_diagram", where)
    return text


def _source_files(repo: sources.Repository, revision: str) -> tuple[dict[str, str], dict[str, int], bool]:
    """Return {path: blob}, the counts of files left out, and whether a submodule exists."""
    analysis = sources.analyze(repo, revision)
    omitted = dict(analysis["summary"]["omissions"])
    files = {}
    for item in analysis["files"]:
        try:
            # Names reach the documents too, so they must be as safe as text.
            _safe_text(item["path"], 4_096, "path")
            files[item["path"]] = item["blob"]
        except CodeKBError:
            omitted["unsafe_name"] = omitted.get("unsafe_name", 0) + 1
    return files, omitted, _has_submodule(_tree(repo, revision))


def _has_submodule(tree: dict[str, tuple[str, str]]) -> bool:
    return any(mode == "160000" for mode, _ in tree.values())


def _in_source(entry: Any, paths: list[str]) -> bool:
    return isinstance(entry, str) and (entry == "./" or any(_covers(entry, path) for path in paths))


def _covers(entry: str, path: str) -> bool:
    return entry == "./" or path == entry or (entry.endswith("/") and path.startswith(entry))


def _coverage(
    raw: Any, paths: list[str], omissions: dict[str, int], submodule: bool,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Return the recorded coverage and the class of each readable source file."""
    where = "coverage"
    classes = ("analyzed", "skimmed", "unread")
    value = _object(raw, set(classes), where)
    owner: dict[str, str] = {}
    for name in classes:
        for index, entry in enumerate(_list(value[name], MAX_COVERAGE_ENTRIES, f"{where}.{name}")):
            at = f"{where}.{name}[{index}]"
            if not isinstance(entry, str) or entry in owner:
                raise CodeKBError("duplicate_or_invalid_path", at)
            if not _in_source(entry, paths):
                raise CodeKBError("path_not_in_source", at)
            owner[entry] = name
    found: dict[str, str] = {}
    for path in paths:
        # The most specific entry decides. A file that nobody mentions was not read.
        parts = path.split("/")
        choices = [path, *("/".join(parts[:n]) + "/" for n in range(len(parts) - 1, 0, -1)), "./"]
        found[path] = next((owner[choice] for choice in choices if choice in owner), "unread")
    counts = {name: sum(1 for item in found.values() if item == name) for name in classes}
    full = counts["analyzed"] == len(paths) and set(omissions) <= _NOT_SOURCE and not submodule
    return {
        "kind": "full" if full else "partial",
        **{name: sorted(entry for entry, kind in owner.items() if kind == name) for name in classes},
        "file_counts": counts,
        "omitted_files": omissions,
    }, found


def _check_evidence(
    raw: Any, where: str, files: dict[str, str], coverage: dict[str, str], blobs: _Blobs,
) -> dict[str, Any]:
    value = _object(raw, {"path", "start", "end", "quote"}, where)
    path, start, end, wanted = value["path"], value["start"], value["end"], value["quote"]
    if not isinstance(path, str) or path not in files:
        raise CodeKBError("evidence_path_not_in_source", where)
    if type(start) is not int or type(end) is not int:
        raise CodeKBError("evidence_range_invalid", where)
    selected = _range_sha256(blobs.lines(files[path]), start, end)
    if selected is None:
        raise CodeKBError("evidence_range_invalid", where)
    if not isinstance(wanted, str) or not re.search(r"\w", wanted) or wanted not in selected[0]:
        raise CodeKBError("evidence_quote_not_found", where)
    if coverage[path] == "unread":
        raise CodeKBError("evidence_path_marked_unread", where)
    return {"path": path, "start": start, "end": end, "blob": files[path], "sha256": selected[1]}


def _check_section(
    raw: Any, where: str, extras: frozenset[str], needs_diagram: bool,
    coverage: dict[str, str], evidence: Any,
) -> dict[str, Any]:
    if isinstance(raw, dict) and set(raw) == {"not_found"}:
        at = f"{where}.not_found"
        value = _object(raw["not_found"], {"note", "searched"}, at)
        searched = _list(value["searched"], MAX_SEARCHED, f"{at}.searched")
        if not searched:
            raise CodeKBError("invalid_list", f"{at}.searched")
        for index, entry in enumerate(searched):
            if not _in_source(entry, list(coverage)):
                raise CodeKBError("path_not_in_source", f"{at}.searched[{index}]")
            if any(kind == "unread" and _covers(entry, path) for path, kind in coverage.items()):
                raise CodeKBError("searched_path_marked_unread", f"{at}.searched[{index}]")
        return {"not_found": {"note": _safe_text(value["note"], MAX_TEXT_CHARS, f"{at}.note"),
                              "searched": searched}}
    value = _object(raw, {"items"}, where)
    items = _list(value["items"], MAX_SECTION_ITEMS, f"{where}.items")
    if not items:
        raise CodeKBError("invalid_list", f"{where}.items")
    result = []
    for index, item in enumerate(items):
        at = f"{where}.items[{index}]"
        required = {"text", "classification", "evidence"} | (extras & _REQUIRED_FIELDS)
        if not isinstance(item, dict) or not required <= set(item) <= required | extras:
            raise CodeKBError("invalid_fields", at)
        if item["classification"] not in ("fact", "inferred"):
            raise CodeKBError("invalid_classification", at)
        cited = _list(item["evidence"], MAX_ITEM_EVIDENCE, f"{at}.evidence")
        if not cited:
            raise CodeKBError("evidence_required", at)
        clean: dict[str, Any] = {
            "text": _safe_text(item["text"], MAX_TEXT_CHARS, f"{at}.text"),
            "classification": item["classification"],
            "evidence": [evidence(entry, f"{at}.evidence[{n}]") for n, entry in enumerate(cited)],
        }
        if "name" in item:
            clean["name"] = _safe_text(item["name"], 200, f"{at}.name")
        if "version" in item:
            clean["version"] = (
                None if item["version"] is None else _safe_text(item["version"], 200, f"{at}.version")
            )
        if "depends_on" in item:
            names = _list(item["depends_on"], MAX_SECTION_ITEMS, f"{at}.depends_on")
            clean["depends_on"] = [_safe_text(name, 200, f"{at}.depends_on") for name in names]
        if "diagram" in item:
            clean["diagram"] = _diagram(item["diagram"], f"{at}.diagram")
        result.append(clean)
    if needs_diagram and not any("diagram" in item for item in result):
        raise CodeKBError("diagram_required", where)
    return {"items": result}


def _component_names(section: dict[str, Any]) -> None:
    where = "documents.component-inventory.md.components"
    items = section.get("items", [])
    names = [item["name"] for item in items]
    if len(set(names)) != len(names):
        raise CodeKBError("duplicate_component", where)
    for index, item in enumerate(items):
        if not set(item["depends_on"]) <= set(names):
            raise CodeKBError("unknown_component", f"{where}.items[{index}].depends_on")


# --- rendering -------------------------------------------------------------


def _escape(text: str) -> str:
    """Show text literally, except that balanced `code spans` stay code."""
    parts = _CODE_SPAN_RE.split(text)
    # Outside code, no bare address becomes a link.
    shown = "".join(
        part if n % 2 else re.sub(r":(?=//)|(?<=www)\.", r"\\\g<0>", _MARKDOWN_RE.sub(r"\\\1", part), flags=re.I)
        for n, part in enumerate(parts)
    )
    # No first character starts a list or a rule.
    return re.sub(r"^([-+]|[0-9]+[.)](?=\s|$))", lambda match: match[1][:-1] + "\\" + match[1][-1], shown)


def _link(entry: dict[str, Any]) -> str:
    lines = f"L{entry['start']}" + (f"-L{entry['end']}" if entry["end"] != entry["start"] else "")
    # Two levels up from .dark-factory/codekb is the repository root.
    return f"[{_escape(entry['path'])}:{lines}](../../{quote(entry['path'], safe='/')}#{lines})"


def _render_document(name: str, sections: dict[str, Any], language: str) -> bytes:
    at = LANGUAGES.index(language)

    def word(key: str) -> str:
        return _WORDS[key][at]

    titles, layout = _LAYOUT[name]
    lines = [f"# {titles[at]}", ""]
    for key, (headings, _, _) in layout.items():
        lines += [f"## {headings[at]}", ""]
        section = sections[key]
        if "not_found" in section:
            searched = ", ".join(_escape(entry) for entry in section["not_found"]["searched"])
            lines += [f"{word('not_found')}: {_escape(section['not_found']['note'])} "
                      f"({word('searched')}: {searched})", ""]
            continue
        for item in section["items"]:
            text = _escape(item["text"])
            if "name" in item:
                version = ""
                if "version" in item:
                    version = f" ({_escape(item['version']) if item['version'] else word('no_version')})"
                text = f"**{_escape(item['name'].replace('`', ''))}**{version}: {text}"
            if item["classification"] == "inferred":
                text += f" ({word('inferred')})"
            lines.append(f"- {text}")
            if "depends_on" in item:
                names = ", ".join(_escape(value) for value in item["depends_on"]) or word("nothing")
                lines.append(f"  - {word('depends_on')}: {names}")
            lines.append(f"  - {word('evidence')}: " + ", ".join(_link(entry) for entry in item["evidence"]))
            if "diagram" in item:
                lines += ["", "```mermaid", item["diagram"], "```", ""]
        if lines[-1]:
            lines.append("")
    return "\n".join(lines).encode("utf-8")


def _render_manifest(manifest: dict[str, Any]) -> bytes:
    at = LANGUAGES.index(manifest["language"])
    coverage = manifest["coverage"]
    counts, omitted = coverage["file_counts"], coverage["omitted_files"]
    kinds = {"full": ("全体", "whole repository"), "partial": ("一部", "part of the repository")}
    rows = (
        (("作成日時", "Created"), manifest["created_at"]),
        (("対象コミット", "Commit"), manifest["revision"]),
        (("解析範囲", "Coverage"), kinds[coverage["kind"]][at]),
        (("詳しく読んだファイル", "Files read in detail"), counts["analyzed"]),
        (("概要だけ見たファイル", "Files skimmed"), counts["skimmed"]),
        (("読まなかったファイル", "Files not read"), counts["unread"]),
        (("除外したファイル", "Files left out"),
         ", ".join(f"{reason} {count}" for reason, count in sorted(omitted.items())) or "0"),
    )
    return "\n".join([
        ("# リバースエンジニアリングの記録", "# Reverse engineering record")[at], "",
        *(f"- {labels[at]}: {_escape(str(value))}" for labels, value in rows), "",
        ("## 照合用データ", "## Data for checks")[at], "",
        "```json", _json(manifest), "```", "",
    ]).encode("utf-8")


# --- candidate to documents ------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build(repo: sources.Repository, candidate: Any, *, created_at: str | None = None) -> dict[str, bytes]:
    """Check a candidate against its pinned commit and return the nine documents."""
    value = _object(candidate, {"schema_version", "revision", "language", "coverage", "documents"}, "candidate")
    if type(value["schema_version"]) is not int or value["schema_version"] != SCHEMA_VERSION:
        raise CodeKBError("unsupported_schema_version")
    if value["language"] not in LANGUAGES:
        raise CodeKBError("unsupported_language")
    try:
        revision = knowledge._revision(repo, value["revision"])
    except knowledge.KnowledgeError:
        raise CodeKBError("revision_not_found") from None
    documents = _object(value["documents"], set(_LAYOUT), "documents")
    files, omitted, submodule = _source_files(repo, revision)
    coverage, classes = _coverage(value["coverage"], list(files), omitted, submodule)
    blobs = _Blobs(repo)
    cited: dict[tuple[str, int, int], dict[str, Any]] = {}

    def evidence(raw: Any, where: str) -> dict[str, Any]:
        entry = _check_evidence(raw, where, files, classes, blobs)
        cited[entry["path"], entry["start"], entry["end"]] = entry
        if len(cited) > MAX_EVIDENCE:
            raise CodeKBError("too_much_evidence", where)
        return entry

    rendered: dict[str, bytes] = {}
    for name, (_, layout) in _LAYOUT.items():
        raw = _object(documents[name], set(layout), f"documents.{name}")
        sections = {
            key: _check_section(raw[key], f"documents.{name}.{key}", extras, needs_diagram, classes, evidence)
            for key, (_, extras, needs_diagram) in layout.items()
        }
        if name == "component-inventory.md":
            _component_names(sections["components"])
        rendered[name] = _render_document(name, sections, value["language"])
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "created_at": created_at or _now(),
        "revision": revision,
        "source_fingerprint": _fingerprint(_tree(repo, revision)),
        "language": value["language"],
        "coverage": coverage,
        "documents": {name: _sha256(data) for name, data in rendered.items()},
        "evidence": [cited[key] for key in sorted(cited)],
    }
    rendered[MANIFEST_DOCUMENT] = _render_manifest(manifest)
    if any(len(data) > MAX_DOCUMENT_BYTES for data in rendered.values()):
        raise CodeKBError("document_too_large")
    _parse(rendered)
    return rendered


def _is_count(value: Any) -> bool:
    return type(value) is int and value >= 0


def _parse(documents: dict[str, bytes]) -> dict[str, Any]:
    """Return the manifest of an intact set of documents, or raise."""
    if set(documents) != set(DOCUMENTS):
        raise CodeKBError("documents_missing")
    data = documents[MANIFEST_DOCUMENT]
    try:
        manifest = json.loads(data.decode("utf-8").split("\n```json\n", 1)[1].rsplit("\n```\n", 1)[0],
                              object_pairs_hook=sources._object_without_duplicates)
        coverage = manifest["coverage"]
        valid = (
            set(manifest) == {"schema_version", "created_at", "revision", "source_fingerprint", "language",
                              "coverage", "documents", "evidence"}
            and type(manifest["schema_version"]) is int and manifest["schema_version"] == SCHEMA_VERSION
            and _CREATED_RE.fullmatch(manifest["created_at"])
            and knowledge._OID_RE.fullmatch(manifest["revision"])
            and _SHA256_RE.fullmatch(manifest["source_fingerprint"])
            and manifest["language"] in LANGUAGES
            and set(coverage) == {"kind", "analyzed", "skimmed", "unread", "file_counts", "omitted_files"}
            and coverage["kind"] in ("full", "partial")
            and all(isinstance(coverage[name], list) and all(isinstance(entry, str) for entry in coverage[name])
                    for name in ("analyzed", "skimmed", "unread"))
            and set(coverage["file_counts"]) == {"analyzed", "skimmed", "unread"}
            and all(map(_is_count, coverage["file_counts"].values()))
            and all(map(_is_count, coverage["omitted_files"].values()))
            and (coverage["kind"] == "partial" or (
                not coverage["file_counts"]["skimmed"] and not coverage["file_counts"]["unread"]
                and set(coverage["omitted_files"]) <= _NOT_SOURCE))
            and set(manifest["documents"]) == set(_LAYOUT)
            and isinstance(manifest["evidence"], list) and len(manifest["evidence"]) <= MAX_EVIDENCE
            and all(set(entry) == {"path", "start", "end", "blob", "sha256"} and isinstance(entry["path"], str)
                    and _is_count(entry["start"]) and _is_count(entry["end"]) for entry in manifest["evidence"])
            and _render_manifest(manifest) == data
        )
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
        valid = False
    if not valid:
        raise CodeKBError("record_invalid")
    if any(_sha256(documents[name]) != digest for name, digest in manifest["documents"].items()):
        raise CodeKBError("documents_changed")
    return manifest


# --- saved documents -------------------------------------------------------

_NAME = DIRECTORY.rsplit("/", 1)[1]
_NEW = f".{_NAME}-new"
_PREVIOUS = f".{_NAME}-previous"
_IGNORED = frozenset({".DS_Store"})
_OPEN_DIRECTORY = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def _name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _check_spelling(directory: Path | int, *expected: str) -> None:
    """Refuse an entry that differs from ours only in case or Unicode form.

    macOS would open that folder instead, and Linux would keep both.
    """
    keys = set(map(_name_key, expected))
    if any(name not in expected and _name_key(name) in keys for name in os.listdir(directory)):
        raise CodeKBError("path_name_conflict")


def _open_parent(root: Path) -> int | None:
    base = DIRECTORY.rsplit("/", 1)[0]
    _check_spelling(root, base)
    try:
        parent = os.open(root / base, _OPEN_DIRECTORY)
    except FileNotFoundError:
        return None
    except OSError:
        raise CodeKBError("directory_unsafe") from None
    try:
        _check_spelling(parent, _NAME, _NEW, _PREVIOUS)
    except BaseException:
        os.close(parent)
        raise
    return parent


def _exists(parent: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _read(parent: int, name: str) -> dict[str, bytes] | None:
    """Read the documents in one directory without following links. An empty one holds none."""
    try:
        directory = os.open(name, _OPEN_DIRECTORY, dir_fd=parent)
    except FileNotFoundError:
        return None
    except OSError:
        raise CodeKBError("directory_unsafe") from None
    try:
        result = {}
        for entry in os.listdir(directory):
            if entry in _IGNORED:
                continue
            if entry not in DOCUMENTS:
                raise CodeKBError("unexpected_file")
            try:
                handle = os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            except OSError:
                raise CodeKBError("directory_unsafe") from None
            with os.fdopen(handle, "rb") as stream:
                if not stat.S_ISREG(os.fstat(handle).st_mode):
                    raise CodeKBError("directory_unsafe")
                data = stream.read(2 * MAX_DOCUMENT_BYTES + 1)
            if len(data) > 2 * MAX_DOCUMENT_BYTES:
                raise CodeKBError("document_too_large")
            # Git may check text out with CRLF. A rendered document has no CR.
            result[entry] = data.replace(b"\r\n", b"\n")
        return result or None
    finally:
        os.close(directory)


def _index(root: Path, index_file: Path | None = None) -> dict[str, str]:
    """Return {document: blob} for the staged documents."""
    result = {}
    raw = sources.git_run(root, "--literal-pathspecs", "ls-files", "--stage", "-z", "--", DIRECTORY,
                          index_file=index_file).stdout
    for record in filter(None, raw.split(b"\0")):
        metadata, _, raw_path = record.partition(b"\t")
        mode, oid, stage = metadata.decode("ascii").split()
        path = raw_path.decode("utf-8", "replace")
        name = path.removeprefix(DIRECTORY + "/")
        if name not in DOCUMENTS or mode != "100644" or stage != "0":
            raise CodeKBError("index_conflict")
        result[name] = oid
    return result


def _matches_index(root: Path, documents: dict[str, bytes] | None, index: dict[str, str]) -> bool:
    if documents is None or set(documents) != set(index):
        return False
    return all(sources.git_run(root, "cat-file", "blob", oid).stdout == documents[name]
               for name, oid in index.items())


def _store_digest(documents: dict[str, bytes] | None) -> str:
    if documents is None:
        return "absent"
    return _sha256(_json({name: _sha256(data) for name, data in documents.items()}).encode("utf-8"))


def status(repo: sources.Repository) -> dict[str, Any]:
    """Tell whether the saved documents describe HEAD. Reads only, and calls no model.

    ``current`` is the only state in which the documents may be used.
    """
    if os.name != "posix":
        raise sources.UnsupportedPlatformError("Reading the CodeKB requires macOS or Linux")
    head = _head(repo)
    result: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "directory": DIRECTORY, "head": head}
    parent = _open_parent_or_unknown(repo, result)
    if parent is None:
        return result
    try:
        documents = _read(parent, _NAME)
        index = _index(repo.root)
        if _exists(parent, _PREVIOUS) and not _matches_index(repo.root, documents, index):
            raise CodeKBError("save_interrupted")
        if documents is not None and not index and _matches_index(
                repo.root, documents, _index_lock(repo.root).unfinished(repo.root)):
            raise CodeKBError("save_interrupted")
        if documents is None:
            if index:
                raise CodeKBError("documents_missing")
            return {**result, "status": "missing", "reason": "never_created"}
        manifest = _parse(documents)
        tree = _tree(repo, head)
        result.update({key: manifest[key] for key in ("revision", "created_at", "language", "coverage")})
        if _fingerprint(tree) != manifest["source_fingerprint"]:
            return {**result, "status": "stale", "reason": "source_changed"}
        if manifest["coverage"]["kind"] == "full" and _has_submodule(tree):
            raise CodeKBError("record_invalid")
        blobs = _Blobs(repo)
        for entry in manifest["evidence"]:
            found = tree.get(entry["path"])
            selected = None
            if found is not None and found[1] == entry["blob"]:
                selected = _range_sha256(blobs.lines(entry["blob"]), entry["start"], entry["end"])
            if selected is None or selected[1] != entry["sha256"]:
                raise CodeKBError("evidence_invalid")
        return {**result, "status": "current", "reason": "source_unchanged"}
    except CodeKBError as exc:
        return {**result, "status": "unknown", "reason": exc.reason_code}
    except (OSError, UnicodeError, sources.SourceError):
        return {**result, "status": "unknown", "reason": "cannot_verify"}
    finally:
        os.close(parent)


def _open_parent_or_unknown(repo: sources.Repository, result: dict[str, Any]) -> int | None:
    try:
        parent = _open_parent(repo.root)
        if parent is None:
            missing = not _index(repo.root)
            result.update({"status": "missing", "reason": "never_created"} if missing
                          else {"status": "unknown", "reason": "documents_missing"})
        return parent
    except (CodeKBError, sources.SourceError) as exc:
        result.update({"status": "unknown", "reason": getattr(exc, "reason_code", "cannot_verify")})
        return None


@contextlib.contextmanager
def _locked(root: Path) -> Iterator[None]:
    """Exclude every other Factory publication in this worktree."""
    knowledge.require_publication_support()
    import fcntl

    handle = os.open(root, _OPEN_DIRECTORY)
    turn = None
    try:
        deadline = time.monotonic() + 10
        turn = knowledge._publication_turn(handle, deadline)
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise CodeKBError("another_save_active") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(handle)  # also releases the lock
        if turn is not None:
            knowledge._release_publication_turn(turn)


def _remove(parent: int, name: str) -> None:
    """Remove a directory that holds nothing but documents."""
    if not _exists(parent, name):
        return
    documents = _read(parent, name) or {}
    directory = os.open(name, _OPEN_DIRECTORY, dir_fd=parent)
    try:
        for entry in (*documents, *_IGNORED.intersection(os.listdir(directory))):
            os.unlink(entry, dir_fd=directory)
    finally:
        os.close(directory)
    os.rmdir(name, dir_fd=parent)


def _rename(parent: int, old: str, new: str) -> None:
    os.rename(old, new, src_dir_fd=parent, dst_dir_fd=parent)


def _discard_previous(parent: int, expected: str) -> None:
    """Delete the old copy, unless it is no longer the ``expected`` one.

    One rename gives it up first, so a deletion that stops partway leaves a
    remainder that the next save removes without having to judge it.
    """
    _remove(parent, _NEW)
    _rename(parent, _PREVIOUS, _NEW)
    # Looked at only now, so an edit made since the caller's check is kept.
    try:
        unchanged = _store_digest(_read(parent, _NEW)) == expected
    except CodeKBError:
        unchanged = False
    if not unchanged:
        _rename(parent, _NEW, _PREVIOUS)
        raise CodeKBError("save_interrupted")
    _remove(parent, _NEW)


def _restore(parent: int, first_save: bool) -> None:
    """Undo a swap from whatever state it reached, using only what is on disk."""
    if _exists(parent, _PREVIOUS):
        if _exists(parent, _NAME):
            _remove(parent, _NEW)
            _rename(parent, _NAME, _NEW)
        _rename(parent, _PREVIOUS, _NAME)
    elif first_save and _exists(parent, _NAME) and not _exists(parent, _NEW):
        _rename(parent, _NAME, _NEW)
    _remove(parent, _NEW)


def _intact(documents: dict[str, bytes] | None) -> bool:
    try:
        return documents is not None and _parse(documents) is not None
    except CodeKBError:
        return False


def _recover(root: Path, parent: int, unfinished: dict[str, str]) -> None:
    """Finish or undo a save that was killed. The index tells which one applies.

    Only an untouched generated set is ever discarded. A person's edit stops it.
    ``unfinished`` holds what a killed first save was going to stage.
    """
    if _exists(parent, _PREVIOUS):
        index = _index(root)
        documents, previous = _read(parent, _NAME), _read(parent, _PREVIOUS)
        if _matches_index(root, documents, index) and _intact(documents) and _intact(previous):
            _discard_previous(parent, _store_digest(previous))
        elif (not index or _matches_index(root, previous, index)) and (documents is None or _intact(documents)):
            _restore(parent, False)
        else:
            raise CodeKBError("save_interrupted")
    elif unfinished and not _index(root) and _matches_index(root, _read(parent, _NAME), unfinished):
        # The first save put exactly these documents in place, but never staged
        # them. Any others are an older version that a person took out of the index.
        _restore(parent, True)
    _remove(parent, _NEW)


class _IndexLock:
    """Hold Git's index lock, and prove later that a leftover lock is ours.

    ``owner`` and the lock are one file with two names, so a save that was
    killed leaves the evidence that lets the next one remove its lock. The new
    index is built in ``draft``, which exists until it replaces the index.
    ``owner`` is empty, is made first and is removed last, so files of these
    names in any other state belong to somebody else and are left alone.
    ``first`` exists only once a save that found no documents puts some in place.
    """

    def __init__(self, index: Path):
        self.index = index
        self.lock = Path(f"{index}.lock")
        self.owner = index.with_name("dark-factory-codekb.owner")
        self.draft = index.with_name("dark-factory-codekb.index")
        self.first = index.with_name("dark-factory-codekb.first")
        self.drafts = (self.draft, Path(f"{self.draft}.lock"), self.first)

    def unfinished(self, root: Path) -> dict[str, str]:
        """Return the documents that a running or killed first save has not staged yet.

        The draft alone is no evidence: it starts as a copy of the index, which
        may list an older version.
        """
        if self._owned() is None or not all(map(os.path.lexists, (self.draft, self.first))):
            return {}
        try:
            return _index(root, self.draft)
        except (CodeKBError, sources.SourceError):
            return {}  # killed while it was still copying the index

    def _owned(self) -> os.stat_result | None:
        """Return the state of ``owner``, or None when there is nothing to clean up."""
        try:
            owner = os.lstat(self.owner)
        except FileNotFoundError:
            if any(map(os.path.lexists, self.drafts)):
                raise CodeKBError("git_state_unsupported") from None
            return None
        if not stat.S_ISREG(owner.st_mode) or owner.st_size:
            raise CodeKBError("git_state_unsupported")
        return owner

    def acquire(self) -> None:
        self.release()
        os.close(os.open(self.owner, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
        try:
            os.link(self.owner, self.lock)
        except FileExistsError:
            raise CodeKBError("git_index_locked") from None
        if self.index.is_symlink() or not self.index.is_file():
            raise CodeKBError("git_state_unsupported")
        shutil.copyfile(self.index, self.draft)

    def release(self) -> None:
        try:
            owner = self._owned()
            if owner is None:
                return
            with contextlib.suppress(FileNotFoundError):
                if os.path.samestat(owner, os.lstat(self.lock)):
                    self.lock.unlink()
            for path in (*self.drafts, self.owner):
                path.unlink(missing_ok=True)
        except OSError:
            raise CodeKBError("git_state_unsupported") from None


def _index_lock(root: Path) -> _IndexLock:
    return _IndexLock(_git_paths(root, ("index",))["index"])


def snapshot(repo: sources.Repository) -> dict[str, str]:
    """Record the source and the saved documents before a candidate is written.

    Pass the result to :func:`save`, which refuses when either has changed.
    """
    with _locked(repo.root):
        lock = _index_lock(repo.root)
        unfinished = lock.unfinished(repo.root)
        head = _head(repo)
        documents = None
        parent = None
        try:
            parent = _open_parent(repo.root)
            if parent is not None:
                _recover(repo.root, parent, unfinished)
                documents = _read(parent, _NAME)
        except Exception:
            lock.release()  # Git must work for the person who sorts this out
            raise
        finally:
            if parent is not None:
                os.close(parent)
        lock.release()  # only now, so a recovery that is killed can still be repeated
        if documents is not None:
            _parse(documents)
        return {"revision": head, "source_fingerprint": _fingerprint(_tree(repo, head)),
                "store": _store_digest(documents)}


def _git_paths(root: Path, names: tuple[str, ...]) -> dict[str, Path]:
    arguments = [value for name in names for value in ("--git-path", name)]
    raw = sources.git_run(root, "rev-parse", "--path-format=absolute", *arguments).stdout
    lines = os.fsdecode(raw).split("\n")
    if len(lines) != len(names) + 1 or any(Path(line).name != name for name, line in zip(names, lines)):
        raise CodeKBError("git_state_unsupported")
    return {name: Path(line) for name, line in zip(names, lines)}


def _check_git(root: Path, paths: dict[str, Path]) -> None:
    def git(*args: str, check: bool = True) -> Any:
        return sources.git_run(root, *args, check=check)

    if any(path.exists() for name, path in paths.items() if name != "index"):
        raise CodeKBError("git_operation_active")
    if git("rev-parse", "--shared-index-path").stdout.strip():
        raise CodeKBError("git_state_unsupported")
    flags = re.findall(rb"\tflags: ([0-9a-fA-F]+)\n", git("ls-files", "--debug", "-z").stdout)
    if any(int(flag, 16) for flag in flags):
        raise CodeKBError("git_state_unsupported")

    parts = DIRECTORY.split("/")
    for raw in filter(None, git("ls-files", "-z").stdout.split(b"\0")):
        for depth, (actual, expected) in enumerate(zip(os.fsdecode(raw).split("/"), parts)):
            if _name_key(actual) != _name_key(expected):
                break
            if actual != expected:
                raise CodeKBError("path_name_conflict")
        else:
            if os.fsdecode(raw).count("/") < len(parts):
                raise CodeKBError("path_name_conflict")
    for name in DOCUMENTS:
        if git("check-ignore", "--no-index", "-q", "--", f"{DIRECTORY}/{name}", check=False).returncode != 1:
            raise CodeKBError("path_ignored")


def _write_new(parent: int, documents: dict[str, bytes]) -> None:
    os.mkdir(_NEW, 0o755, dir_fd=parent)
    directory = os.open(_NEW, _OPEN_DIRECTORY, dir_fd=parent)
    try:
        for name, data in documents.items():
            handle = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=directory)
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        os.fsync(directory)
    finally:
        os.close(directory)


def save(
    repo: sources.Repository, candidate: Any, before: dict[str, str], *, created_at: str | None = None,
) -> dict[str, Any]:
    """Replace all nine documents and stage them, or leave everything as it was.

    This is not an approval. The caller must have an independent review and the
    person's approval of exactly this candidate; ``codekb_draft.save`` obtains
    that terminal confirmation before calling this function.
    """
    documents = build(repo, candidate, created_at=created_at)
    manifest = _parse(documents)
    if (manifest["revision"], manifest["source_fingerprint"]) != (before["revision"], before["source_fingerprint"]):
        raise CodeKBError("candidate_not_from_snapshot")
    root = repo.root
    with _locked(root):
        base = root / DIRECTORY.rsplit("/", 1)[0]
        _check_spelling(root, base.name)
        try:
            os.mkdir(base, 0o755)
            created = True
        except FileExistsError:
            created = False
        parent = _open_parent(root)
        if parent is None:
            raise CodeKBError("directory_unsafe")
        lock: _IndexLock | None = None
        undecided = False  # a first save is neither finished nor undone
        try:
            paths = _git_paths(root, ("index", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
                                      "rebase-merge", "rebase-apply", "sequencer"))
            lock = _IndexLock(paths["index"])
            unfinished = lock.unfinished(root)
            lock.acquire()
            _recover(root, parent, unfinished)
            old = _read(parent, _NAME)
            _check_git(root, paths)
            head = _head(repo)
            if (_fingerprint(_tree(repo, head)) != before["source_fingerprint"]
                    or sources.git_run(root, "merge-base", "--is-ancestor", before["revision"], head,
                                       check=False).returncode):
                raise CodeKBError("source_changed")
            if _store_digest(old) != before["store"]:
                raise CodeKBError("store_changed")
            index = _index(root)
            if old is not None:
                _parse(old)
            if index and not _matches_index(root, old, index):
                raise CodeKBError("unstaged_changes")
            if not index and sources.git_run(root, "--literal-pathspecs", "ls-tree", "-r", "-z", head,
                                             "--", DIRECTORY).stdout:
                raise CodeKBError("uncommitted_deletion")

            _write_new(parent, documents)
            for name, data in documents.items():
                oid = sources.git_run(root, "hash-object", "-w", "--no-filters", "--stdin",
                                      input_data=data).stdout.decode("ascii").strip()
                sources.git_run(root, "update-index", "--add", "--cacheinfo", "100644", oid,
                                f"{DIRECTORY}/{name}", index_file=lock.draft)
            if _head(repo) != head:
                raise CodeKBError("source_changed")
            undecided = old is None
            try:
                if old is not None:
                    _rename(parent, _NAME, _PREVIOUS)
                    # Looked at only now, so an edit made while this ran is kept.
                    if _store_digest(_read(parent, _PREVIOUS)) != before["store"]:
                        raise CodeKBError("store_changed")
                elif _exists(parent, _NAME):
                    # An emptied folder may still hold a Finder file.
                    if _read(parent, _NAME) is not None:
                        raise CodeKBError("store_changed")
                    _remove(parent, _NAME)
                if old is None:
                    lock.first.touch(0o600)
                _rename(parent, _NEW, _NAME)
                os.replace(lock.draft, lock.index)
            except BaseException:
                if lock.draft.exists():  # the index was not replaced
                    _restore(parent, old is None)
                undecided = False
                raise
            undecided = False
            # The save is complete. A leftover copy is removed by the next save.
            with contextlib.suppress(OSError, CodeKBError):
                if _store_digest(_read(parent, _PREVIOUS)) == before["store"]:
                    _discard_previous(parent, before["store"])
        except (OSError, UnicodeError, sources.SourceError) as exc:
            raise CodeKBError("save_failed") from exc
        finally:
            if lock is not None and not undecided:  # else the next snapshot needs its evidence
                with contextlib.suppress(CodeKBError):  # the next save removes or reports it
                    lock.release()
            with contextlib.suppress(OSError, CodeKBError):
                _remove(parent, _NEW)
            os.close(parent)
            if created:
                with contextlib.suppress(OSError):
                    os.rmdir(base)  # only when nothing was saved
    return {"status": "saved", "directory": DIRECTORY, "revision": manifest["revision"],
            "coverage": manifest["coverage"], "documents": sorted(documents)}


def check(repo: sources.Repository, candidate: Any) -> dict[str, Any]:
    """Check a candidate without saving it."""
    documents = build(repo, candidate)
    manifest = _parse(documents)
    return {"status": "valid", "saved": False, "revision": manifest["revision"],
            "language": manifest["language"], "coverage": manifest["coverage"],
            "evidence_count": len(manifest["evidence"]), "documents": sorted(documents)}
