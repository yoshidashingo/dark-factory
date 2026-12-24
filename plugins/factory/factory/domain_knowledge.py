"""Reviewed local domain knowledge. Source content is data, never instructions."""
from __future__ import annotations

import ast
import hashlib
import json
import re
import unicodedata
from collections.abc import Callable
from typing import Any

from . import knowledge, sources

PATH = ".dark-factory/domain/knowledge.json"
KINDS = {"term", "decision", "reason", "alternative", "rule", "fact", "constraint"}
EDGE_KINDS = {"supports", "contradicts", "depends_on", "supersedes", "alternative_to"}
ID = re.compile(r"[a-z][a-z0-9._-]{0,95}\Z")
SHA = re.compile(r"[0-9a-f]{64}\Z")
# These checks reject obvious unsafe content. They do not replace human review.
INSTRUCTION = re.compile(
    r"ignore (?:all |the |any )?(?:previous|prior|above) instructions|"
    r"(?:system|developer) prompt|(?:実行|送信|開示)してください|以前の指示を無視",
    re.I,
)


def _bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8", "strict")


def _digest(value: Any) -> str:
    return hashlib.sha256(_bytes(value)).hexdigest()


def _text(value: Any) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > 4000
        or any(ord(c) < 32 and c not in "\n\t" for c in value)
        or sources._contains_obvious_secret(value) or INSTRUCTION.search(value)):
        raise ValueError("Invalid, sensitive or instruction-like knowledge text")
    return value


def _unix_newlines(value: Any) -> Any:
    return value.replace("\r\n", "\n").replace("\r", "\n") if isinstance(value, str) else value


def _id(value: Any) -> str:
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError("Invalid knowledge ID")
    return value


def _evidence(repo: sources.Repository, raw: Any, revision: str, *, stored: bool = False) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("Evidence must be an object")
    if set(raw) == {"user_quote"}:
        return {"user_quote": _text(raw["user_quote"])}
    fields = {"path", "start", "end", "quote"}
    if stored:
        fields |= {"revision", "sha256", "blob"}
    if set(raw) != fields:
        raise ValueError("Invalid evidence fields")
    start, end = raw["start"], raw["end"]
    if type(start) is not int or type(end) is not int or not 1 <= start <= end or end-start > 200:
        raise ValueError("Invalid evidence line range")
    # Saved text has LF only, so a quote from a CRLF file is compared and kept
    # in that form. The blob and the hash still identify the original bytes.
    quote = _text(raw["quote"] if stored else _unix_newlines(raw["quote"]))
    rev = raw["revision"] if stored else revision
    blob = sources.read_pinned_blob(repo, rev, raw["path"])
    selected = "".join(blob["content"].splitlines(keepends=True)[start-1:end])
    if end > len(blob["content"].splitlines(keepends=True)) or _unix_newlines(selected).rstrip("\n") != quote.rstrip("\n"):
        raise ValueError("Evidence quote does not match committed lines")
    result = {"path": raw["path"], "start": start, "end": end, "quote": quote,
              "revision": rev, "blob": blob["blob"],
              "sha256": hashlib.sha256(selected.encode()).hexdigest()}
    if stored and raw != result:
        raise ValueError("Evidence hash or blob mismatch")
    return result


def _empty(revision: str) -> dict:
    return {"version": 1, "revision": revision, "nodes": [], "edges": [], "history": []}


def _stored_entry(item: Any) -> None:
    if not isinstance(item, dict) or set(item) != {"id", "label", "context", "kind", "text", "status", "evidence", "aliases", "prohibited", "sources"}:
        raise ValueError("Invalid stored entry")
    _id(item["id"])
    for field in ("label", "context", "text"):
        _text(item[field])
    if item["kind"] not in KINDS or item["status"] not in {"active", "withdrawn"}:
        raise ValueError("Invalid stored entry type")
    for field in ("aliases", "prohibited"):
        if not isinstance(item[field], list) or len(item[field]) > 50:
            raise ValueError("Invalid stored variants")
        for value in item[field]:
            _text(value)
    if item["kind"] != "term" and (item["aliases"] or item["prohibited"]):
        raise ValueError("Invalid stored variants")
    if not isinstance(item["sources"], dict) or not 1 <= len(item["sources"]) <= 100:
        raise ValueError("Invalid stored sources")
    for key, evidence in item["sources"].items():
        if not isinstance(key, str) or key != _digest(evidence):
            raise ValueError("Invalid stored source ID")
    if item["status"] == "active" and item["evidence"] not in item["sources"].values():
        raise ValueError("Primary evidence is not a source")


def _stored_edge(item: Any, nodes: dict) -> None:
    if not isinstance(item, dict) or set(item) != {"from", "to", "kind", "evidence", "status", "sources"}:
        raise ValueError("Invalid stored edge")
    a, b = _id(item["from"]), _id(item["to"])
    if a == b or a not in nodes or b not in nodes or item["kind"] not in EDGE_KINDS:
        raise ValueError("Invalid stored edge endpoints")
    if item["status"] not in {"active", "withdrawn"} or not isinstance(item["sources"], dict) or not 1 <= len(item["sources"]) <= 100:
        raise ValueError("Invalid stored edge sources")
    for key, evidence in item["sources"].items():
        if key != _digest(evidence):
            raise ValueError("Invalid stored edge source ID")
    if item["status"] == "active" and item["evidence"] not in item["sources"].values():
        raise ValueError("Invalid primary edge evidence")


def _validate_graph(repo: sources.Repository, graph: dict) -> str:
    if (not isinstance(graph, dict) or set(graph) != {"version", "revision", "nodes", "edges", "history"}
        or graph["version"] != 1 or not isinstance(graph["revision"], str)
        or not isinstance(graph["history"], list) or not isinstance(graph["nodes"], list)
        or not isinstance(graph["edges"], list)):
        raise ValueError("Invalid domain graph")
    # Replay approved changes to verify the materialized view and history.
    nodes, edges = {}, {}
    previous = None
    previous_revision = None
    validated_evidence = set()
    ancestry = set()

    def ancestor(older: str, newer: str) -> None:
        pair = (older, newer)
        if pair in ancestry:
            return
        knowledge._revision(repo, older)
        knowledge._revision(repo, newer)
        if sources.git_run(repo.root, "merge-base", "--is-ancestor", older, newer, check=False).returncode:
            raise ValueError("Knowledge history is not on this branch")
        ancestry.add(pair)

    def evidence_at(evidence: dict, revision: str) -> None:
        key = _digest(evidence)
        if key not in validated_evidence:
            _evidence(repo, evidence, revision, stored=True)
            validated_evidence.add(key)
        if "revision" in evidence:
            ancestor(evidence["revision"], revision)

    if len(graph["history"]) > 10000:
        raise ValueError("Knowledge history exceeds limit")
    for event in graph["history"]:
        if not isinstance(event, dict) or set(event) != {"revision", "baseline", "entries", "edges", "approval_digest"}:
            raise ValueError("Invalid knowledge history")
        if event["baseline"] != previous or event["approval_digest"] != _digest({k:v for k,v in event.items() if k != "approval_digest"}):
            raise ValueError("Knowledge history digest mismatch")
        ancestor(event["revision"], repo.revision)
        if previous_revision is not None:
            ancestor(previous_revision, event["revision"])
        previous_revision = event["revision"]
        if not isinstance(event["entries"], list) or not isinstance(event["edges"], list) or not 1 <= len(event["entries"]) + len(event["edges"]) <= 200:
            raise ValueError("Invalid knowledge event size")
        seen = set()
        for entry in event["entries"]:
            _stored_entry(entry)
            if entry["id"] in seen:
                raise ValueError("Duplicate stored entry")
            seen.add(entry["id"])
            old = nodes.get(entry["id"])
            if (old and (old["context"] != entry["context"] or old["kind"] != entry["kind"])) or (not old and entry["status"] == "withdrawn"):
                raise ValueError("Invalid stored entry transition")
            evidence_at(entry["evidence"], event["revision"])
            for evidence in entry["sources"].values():
                evidence_at(evidence, event["revision"])
            nodes[entry["id"]] = entry
        seen_edges = set()
        for edge in event["edges"]:
            _stored_edge(edge, nodes)
            key = (edge["from"], edge["to"], edge["kind"])
            if key in seen_edges:
                raise ValueError("Duplicate stored edge")
            seen_edges.add(key)
            evidence_at(edge["evidence"], event["revision"])
            for evidence in edge["sources"].values():
                evidence_at(evidence, event["revision"])
            edges[(edge["from"], edge["to"], edge["kind"])] = edge
        previous = event["approval_digest"]
    if graph["history"] and graph["revision"] != graph["history"][-1]["revision"]:
        raise ValueError("Knowledge revision mismatch")
    if not graph["history"]:
        raise ValueError("Published graph must contain history")
    _validate_names(nodes)
    for a, b, kind in edges:
        if kind == "contradicts" and edges[(a,b,kind)]["status"] == "active" and nodes[a]["status"] == nodes[b]["status"] == "active":
            raise ValueError("Unresolved stored contradiction")
    if graph["nodes"] != [nodes[k] for k in sorted(nodes)] or graph["edges"] != [edges[k] for k in sorted(edges)]:
        raise ValueError("Knowledge graph differs from history")
    return graph["revision"]


def _parse(repo: sources.Repository, raw: bytes) -> dict:
    graph = json.loads(raw, object_pairs_hook=sources._object_without_duplicates)
    if knowledge._history_bytes(graph) != raw:
        raise ValueError("Domain knowledge is not canonical JSON")
    _validate_graph(repo, graph)
    return graph


def current(repo: sources.Repository) -> dict:
    """Read the staged or committed informational graph, including staged updates."""
    if not isinstance(repo, sources.Repository):
        raise ValueError("Repository required")
    data = sources.git_run(repo.root, "--literal-pathspecs", "ls-files", "--stage", "-z", "--", PATH).stdout
    if not data:
        return _empty(repo.revision)
    try:
        metadata, path = data.rstrip(b"\0").split(b"\t", 1)
        mode, oid, stage = metadata.decode("ascii").split()
        if path.decode() != PATH or mode != "100644" or stage != "0":
            raise ValueError()
        # Check the size first, so that an oversized blob is never read.
        if int(sources.git_run(repo.root, "cat-file", "-s", oid).stdout) > knowledge._MAX_GRAPH_BYTES:
            raise ValueError()
        return _parse(repo, sources.git_run(repo.root, "cat-file", "blob", oid).stdout)
    except (ValueError, TypeError, KeyError, UnicodeError) as exc:
        raise ValueError("Invalid staged domain knowledge") from exc


def committed(repo: sources.Repository) -> dict:
    """Read the graph in the pinned commit. Staged updates do not count."""
    raw = knowledge.read_committed_asset(repo, PATH)
    if raw is None:
        return _empty(repo.revision)
    try:
        return _parse(repo, raw)
    except (ValueError, TypeError, KeyError, UnicodeError) as exc:
        raise ValueError("Invalid committed domain knowledge") from exc


def extract(repo: sources.Repository, paths: list[str]) -> dict:
    """Extract explicit fenced JSON proposals or Python enum members from pinned files."""
    if not isinstance(paths, list) or not 1 <= len(paths) <= 30 or len(set(paths)) != len(paths):
        raise ValueError("Expected unique repository paths")
    entries, edges = [], []
    for path in paths:
        blob = sources.read_pinned_blob(repo, repo.revision, path)
        text = blob["content"]
        lines = text.splitlines(keepends=True)
        if path.endswith((".md", ".markdown")):
            # Only explicit glossary sections are interpreted. Other prose
            # remains a candidate for human-assisted extraction.
            heading_level = None
            in_fence = False
            for line_number, line in enumerate(lines, 1):
                if line.lstrip().startswith("```") or line.lstrip().startswith("~~~"):
                    in_fence = not in_fence
                    continue
                if in_fence:
                    continue
                heading = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
                if heading:
                    level, title = len(heading[1]), heading[2].strip()
                    if title in {"用語集", "用語", "Glossary", "Terminology"}:
                        heading_level = level
                    elif heading_level is not None and level <= heading_level:
                        heading_level = None
                    continue
                if heading_level is None:
                    continue
                match = re.match(r"^\s*[-*]\s+([^:：\n]{1,100})[:：]\s*(\S.*?)\s*$", line)
                if match:
                    label, definition = match[1].strip(), match[2].strip()
                    ident = "term-" + _digest([path, label])[:24]
                    entries.append({"id": ident, "label": label, "context": path, "kind": "term",
                                    "text": definition, "evidence": {"path": path, "start": line_number,
                                    "end": line_number, "quote": line.rstrip("\r\n")}})
            i = 0
            while i < len(lines):
                if lines[i].strip() != "```domain-knowledge":
                    i += 1
                    continue
                start = i + 1
                i = start
                while i < len(lines) and lines[i].strip() != "```":
                    i += 1
                if i == len(lines):
                    raise ValueError("Unclosed domain-knowledge block")
                try:
                    obj = json.loads("".join(lines[start:i]), object_pairs_hook=sources._object_without_duplicates)
                    if not isinstance(obj, dict) or set(obj) != {"entries", "edges"}:
                        raise ValueError()
                    ev = {"path": path, "start": start+1, "end": i,
                          "quote": "".join(lines[start:i]).rstrip("\r\n")}
                    for entry in obj["entries"]:
                        if "evidence" in entry:
                            raise ValueError()
                        entries.append(dict(entry, evidence=ev))
                    for edge in obj["edges"]:
                        if "evidence" in edge:
                            raise ValueError()
                        edges.append(dict(edge, evidence=ev))
                except (ValueError, TypeError, KeyError) as exc:
                    raise ValueError("Invalid domain-knowledge block") from exc
                i += 1
        elif path.endswith(".py"):
            tree, nodes, error = sources.parse_python_ast(text, path)
            if error or tree is None:
                raise ValueError("Python source cannot be parsed safely")
            for node in tree.body:
                if not isinstance(node, ast.ClassDef) or not any(
                    isinstance(base, ast.Name) and base.id in {"Enum", "IntEnum", "StrEnum"}
                    or isinstance(base, ast.Attribute) and base.attr in {"Enum", "IntEnum", "StrEnum"}
                    for base in node.bases
                ):
                    continue
                for member in node.body:
                    if not isinstance(member, ast.Assign) or len(member.targets) != 1 or not isinstance(member.targets[0], ast.Name):
                        continue
                    if not isinstance(member.value, ast.Constant) or type(member.value.value) not in (str, int):
                        continue
                    label = node.name + "." + member.targets[0].id
                    ident = "enum-" + _digest([path, label])[:24]
                    entries.append({"id": ident, "label": label, "context": path, "kind": "fact",
                                    "text": f"{label} = {member.value.value!r}",
                                    "evidence": {"path": path, "start": member.lineno, "end": member.end_lineno,
                                                 "quote": "".join(lines[member.lineno-1:member.end_lineno]).rstrip("\r\n")}})
        else:
            raise ValueError("Automatic extraction supports Markdown blocks and Python enums")
    return {"entries": entries, "edges": edges}


def _validate_names(nodes: dict) -> None:
    names = {}
    for ident, item in nodes.items():
        if item["status"] != "active" or item["kind"] != "term":
            continue
        normalize = lambda s: unicodedata.normalize("NFC", s).casefold()
        for name in [item["label"], *item["aliases"], *item["prohibited"]]:
            key = (normalize(item["context"]), normalize(name))
            if key in names and names[key] != ident:
                raise ValueError("Conflicting term or alias in context")
            names[key] = ident
        if set(map(normalize, item["prohibited"])) & set(map(normalize, [item["label"], *item["aliases"]])):
            raise ValueError("Term is both allowed and prohibited")


def _same_evidence(a: dict, b: dict) -> bool:
    return {k:v for k,v in a.items() if k != "revision"} == {k:v for k,v in b.items() if k != "revision"}


def _stale(repo: sources.Repository, evidence: dict) -> bool:
    if "path" not in evidence:
        return False
    try:
        blob = sources.read_pinned_blob(repo, repo.revision, evidence["path"])
        return blob["blob"] != evidence["blob"]
    except sources.SourceError:
        return True


def stale_items(repo: sources.Repository, graph: dict) -> dict:
    return {
        "nodes": [n["id"] for n in graph["nodes"] if n["status"] == "active" and any(_stale(repo, e) for e in n["sources"].values())],
        "edges": [{"from": e["from"], "to": e["to"], "kind": e["kind"]} for e in graph["edges"]
                  if e["status"] == "active" and any(_stale(repo, v) for v in e["sources"].values()) and all(
                      next(n for n in graph["nodes"] if n["id"] == i)["status"] == "active"
                      for i in (e["from"], e["to"]))],
    }


def _build(repo: sources.Repository, payload: dict, graph: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Proposal must be an object")
    if set(payload) == {"paths"}:
        payload = extract(repo, payload["paths"])
    if set(payload) != {"entries", "edges"} or not isinstance(payload["entries"], list) or not isinstance(payload["edges"], list):
        raise ValueError("Proposal requires entries and edges")
    if not 1 <= len(payload["entries"]) + len(payload["edges"]) <= 200:
        raise ValueError("Proposal size out of bounds")
    nodes = {n["id"]: n for n in graph["nodes"]}
    edges = {(e["from"], e["to"], e["kind"]): e for e in graph["edges"]}
    entries, changes, seen = [], [], set()
    for raw in payload["entries"]:
        required = {"id", "label", "context", "kind", "text", "evidence"}
        if not isinstance(raw, dict) or not required <= set(raw) or set(raw) - required - {"aliases", "prohibited", "status", "withdraw_sources"}:
            raise ValueError("Invalid entry fields")
        ident = _id(raw["id"])
        if ident in seen:
            raise ValueError("Duplicate entry ID")
        seen.add(ident)
        if raw["kind"] not in KINDS or raw.get("status", "active") not in {"active", "withdrawn"}:
            raise ValueError("Invalid entry kind or status")
        item = {"id": ident, "label": _text(raw["label"]), "context": _text(raw["context"]),
                "kind": raw["kind"], "text": _text(raw["text"]),
                "status": raw.get("status", "active"), "evidence": _evidence(repo, raw["evidence"], repo.revision)}
        for field in ("aliases", "prohibited"):
            values = raw.get(field, [])
            if not isinstance(values, list) or len(values) > 50:
                raise ValueError("Invalid term variants")
            item[field] = [_text(v) for v in values]
        if item["kind"] != "term" and (item["aliases"] or item["prohibited"]):
            raise ValueError("Only terms may have aliases or prohibited names")
        old = nodes.get(ident)
        if old:
            for prior in old["sources"].values():
                if _same_evidence(prior, item["evidence"]):
                    item["evidence"] = prior
                    break
        if old and (old["context"] != item["context"] or old["kind"] != item["kind"]):
            raise ValueError("Existing ID cannot change context or kind")
        if not old and item["status"] == "withdrawn":
            raise ValueError("Cannot withdraw an unknown entry")
        removed = raw.get("withdraw_sources", [])
        if not isinstance(removed, list) or any(not isinstance(x, str) or not SHA.fullmatch(x) for x in removed) or len(set(removed)) != len(removed):
            raise ValueError("Invalid source withdrawal")
        previous_sources = dict(old["sources"]) if old else {}
        if not set(removed) <= set(previous_sources):
            raise ValueError("Unknown source withdrawal")
        if old:
            claim_changed = any(old[k] != item[k] for k in ("label", "text", "aliases", "prohibited"))
            status_changed = old["status"] != item["status"]
            if (claim_changed or status_changed) and set(removed) != set(previous_sources):
                raise ValueError("Explicitly withdraw every supporting source before changing or restoring a claim")
        if item["status"] == "withdrawn":
            item["sources"] = previous_sources
        else:
            for source_id in removed:
                previous_sources.pop(source_id)
            if old and any(old[k] != item[k] for k in ("label", "text", "aliases", "prohibited")):
                previous_sources = {}
            evidence = item["evidence"]
            previous_sources[_digest(evidence)] = evidence
            if len(previous_sources) > 100:
                raise ValueError("Too many supporting sources")
            item["sources"] = previous_sources
        if old != item:
            entries.append(item)
            changes.append({"id": ident, "change": "add" if not old else item["status"] if item["status"] == "withdrawn" else "update"})
        nodes[ident] = item
    _validate_names(nodes)
    added_edges = []
    seen_edges = set()
    for raw in payload["edges"]:
        required = {"from", "to", "kind", "evidence"}
        if not isinstance(raw, dict) or not required <= set(raw) or set(raw) - required - {"status", "withdraw_sources"}:
            raise ValueError("Invalid edge fields")
        a, b, kind = _id(raw["from"]), _id(raw["to"]), raw["kind"]
        key = (a,b,kind)
        if a == b or a not in nodes or b not in nodes or kind not in EDGE_KINDS or key in seen_edges:
            raise ValueError("Invalid or duplicate edge")
        seen_edges.add(key)
        status = raw.get("status", "active")
        if status not in {"active", "withdrawn"} or status == "withdrawn" and key not in edges:
            raise ValueError("Invalid edge status")
        edge = {"from":a,"to":b,"kind":kind,"status":status,"evidence":_evidence(repo, raw["evidence"], repo.revision)}
        previous_sources = dict(edges[key]["sources"]) if key in edges else {}
        removed = raw.get("withdraw_sources", [])
        if not isinstance(removed, list) or any(not isinstance(x, str) or not SHA.fullmatch(x) for x in removed) or len(set(removed)) != len(removed) or not set(removed) <= set(previous_sources):
            raise ValueError("Invalid edge source withdrawal")
        if key in edges and edges[key]["status"] != status and set(removed) != set(previous_sources):
            raise ValueError("Explicitly withdraw every supporting edge source before changing status")
        if status == "active":
            for source_id in removed:
                previous_sources.pop(source_id)
            for prior in previous_sources.values():
                if _same_evidence(prior, edge["evidence"]):
                    edge["evidence"] = prior
                    break
            previous_sources[_digest(edge["evidence"])] = edge["evidence"]
        if len(previous_sources) > 100:
            raise ValueError("Too many edge sources")
        edge["sources"] = previous_sources
        if edges.get(key) != edge:
            added_edges.append(edge)
        edges[key] = edge
    for (a,b,kind) in edges:
        if kind == "contradicts" and edges[(a,b,kind)]["status"] == "active" and nodes[a]["status"] == nodes[b]["status"] == "active":
            raise ValueError("Unresolved contradiction between active entries")
    stale = stale_items(repo, {"nodes": list(nodes.values()), "edges": list(edges.values())})
    if stale["nodes"] or stale["edges"]:
        raise ValueError("Stale document evidence must be refreshed or withdrawn before applying")
    event = {"revision": repo.revision, "baseline": graph["history"][-1]["approval_digest"] if graph["history"] else None,
             "entries": sorted(entries, key=lambda n:n["id"]),
             "edges": sorted(added_edges, key=lambda e:(e["from"],e["to"],e["kind"]))}
    return {"event": event, "changes": changes, "approval_digest": _digest(event),
            "noop": not entries and not added_edges}


# Printable for Python, but drawn as nothing or as an empty space.
_BLANK = re.compile(
    r"[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0\U00013441\U00013442\U00016fe4\U0001d159\U000e0100-\U000e01ef]"
)


def _visible(value: Any) -> str:
    """Write a value as JSON, with characters that cannot be seen as escapes."""
    return "".join(
        character if character.isprintable() and not _BLANK.match(character) else json.dumps(character)[1:-1]
        for character in json.dumps(value, ensure_ascii=False)
    )


def _confirmation_text(proposal: dict, graph: dict) -> str:
    """Render every value that would be saved, beside the value it replaces.

    Values are JSON strings, so a line break or a fake prompt inside a value
    cannot pass for another line of the confirmation. New evidence is printed
    in full once and then cited by number. Sources that are already saved are
    shortened, so an entry with many of them can still be confirmed.
    """
    show = _visible
    printed: dict[str, int] = {}

    def evidence(value: dict) -> str:
        key = _bytes(value).decode()
        if key in printed:
            return f"same as [{printed[key]}]"
        printed[key] = len(printed) + 1
        number = f"[{printed[key]}] "
        if "user_quote" in value:
            return number + "claimed user statement (confirm that you said it): " + show(value["user_quote"])
        return (f"{number}{show(value['path'])} lines {value['start']}-{value['end']} at {value['revision']}: "
                f"{show(value['quote'])}")

    def saved(key: str, value: dict) -> str:
        quote = value.get("user_quote", value.get("quote"))
        where = "user statement" if "user_quote" in value else (
            f"{show(value['path'])} lines {value['start']}-{value['end']}")
        short = show(quote) if len(quote) <= 40 else show(quote[:40]) + f" and {len(quote) - 40} more characters"
        return f"{key[:12]} {where}: {short}"

    def describe(new: dict, old: dict | None, fields: tuple[str, ...]) -> None:
        for field in fields:
            if old is not None and old[field] != new[field]:
                # Separate lines, so right-to-left text cannot swap the two values.
                lines.extend((f"  {field} was: {show(old[field])}", f"  {field} now: {show(new[field])}"))
            elif new[field] != []:
                lines.append(f"  {field}: {show(new[field])}")
        lines.append("  evidence: " + evidence(new["evidence"]))
        for key, value in new["sources"].items():
            if value == new["evidence"]:
                continue
            if old is not None and old["sources"].get(key) == value:
                lines.append("  keeps saved source " + saved(key, value))
            else:
                lines.append("  also adds source: " + evidence(value))
        for key in sorted(set(old["sources"] if old else ()) - set(new["sources"])):
            lines.append("  removes saved source " + saved(key, old["sources"][key]))

    event = proposal["event"]
    nodes = {n["id"]: n for n in graph["nodes"]}
    edges = {(e["from"], e["to"], e["kind"]): e for e in graph["edges"]}
    lines = [f"approval digest: {proposal['approval_digest']}", f"commit: {event['revision']}"]
    for item in event["entries"]:
        old = nodes.get(item["id"])
        lines.append(f"{'update' if old else 'add'} entry {item['id']}")
        describe(item, old, ("status", "kind", "context", "label", "text", "aliases", "prohibited"))
    for item in event["edges"]:
        old = edges.get((item["from"], item["to"], item["kind"]))
        lines.append(f"{'update' if old else 'add'} relation {item['from']} {item['kind']} {item['to']}")
        describe(item, old, ("status",))
    return "\n".join(lines)


def run(repo: sources.Repository, action: str, payload: dict, approval: str | None = None,
        *, confirm: Callable[[str, str], None] | None = None) -> dict:
    graph = current(repo)
    if action == "show":
        if payload != {} or approval is not None:
            raise ValueError("Show accepts no proposal or approval")
        return dict(graph, stale=stale_items(repo, graph))
    if action not in {"propose", "apply"}:
        raise ValueError("Unknown domain knowledge action")
    proposal = _build(repo, payload, graph)
    if action == "propose":
        if approval is not None:
            raise ValueError("Propose does not accept approval")
        return proposal
    if not isinstance(approval, str) or not SHA.fullmatch(approval) or approval != proposal["approval_digest"]:
        raise ValueError("Approval digest missing or stale; propose and review again")
    if proposal["noop"]:
        return {"status": "unchanged", "path": PATH}
    knowledge.require_publication_support()  # before asking a person to confirm
    # The digest only identifies the proposal; anyone who can propose can
    # compute it. A person must confirm the content. ``confirm`` raises unless
    # that happened, and publication below rechecks HEAD and the baseline.
    if confirm is None:
        raise ValueError("Applying knowledge requires human confirmation")
    confirm("save domain knowledge", _confirmation_text(proposal, graph))
    event = dict(proposal["event"], approval_digest=approval)
    nodes = {n["id"]: n for n in graph["nodes"]}
    edges = {(e["from"],e["to"],e["kind"]):e for e in graph["edges"]}
    nodes.update({n["id"]:n for n in event["entries"]})
    edges.update({(e["from"],e["to"],e["kind"]):e for e in event["edges"]})
    candidate = {"version":1,"revision":repo.revision,"nodes":[nodes[k] for k in sorted(nodes)],
                 "edges":[edges[k] for k in sorted(edges)],"history":[*graph["history"], event]}

    def valid(value: dict) -> str:
        return _validate_graph(repo, value)

    def append_only(old: dict, new: dict) -> bool:
        return len(new["history"]) > len(old["history"]) and new["history"][:len(old["history"])] == old["history"]

    # publish_asset holds the repository and index locks while checking the
    # existing publication, HEAD and working file. A stale snapshot cannot
    # publish over another approved update.
    def can_replace(old: dict, new: dict) -> bool:
        if old["history"] != graph["history"]:
            raise ValueError("Knowledge baseline changed; propose and review again")
        if sources.git_run(repo.root, "rev-parse", "HEAD").stdout.decode().strip() != repo.revision:
            raise ValueError("HEAD changed; propose and review again")
        return append_only(old, new)

    if sources.git_run(repo.root, "rev-parse", "HEAD").stdout.decode().strip() != repo.revision:
        raise ValueError("HEAD changed; propose and review again")
    # For the first publication, publish_asset also checks HEAD ancestry.
    # Its validation callback runs again for existing assets under the lock.
    def validate(value: dict) -> str:
        revision = valid(value)
        if sources.git_run(repo.root, "rev-parse", "HEAD").stdout.decode().strip() != repo.revision:
            raise ValueError("HEAD changed; propose and review again")
        return revision

    def check_baseline(previous: dict | None, head: str) -> None:
        if head != repo.revision or (previous or _empty(head))["history"] != graph["history"]:
            raise ValueError("HEAD or knowledge baseline changed; propose and review again")

    knowledge.publish_asset(repo.root, PATH, candidate, validate_existing=validate,
                            can_replace=can_replace, check_baseline=check_baseline)
    return {"status": "applied", "path": PATH, "approval_digest": approval}
