"""Trace approved domain knowledge to source code and back. Read-only.

Everything is read from the pinned commit. A relation is ``confirmed`` only when
an approved evidence range is unchanged and lies inside the definition it is
linked to. Matching names or text, and static references, stay ``inferred``.
An old link whose evidence or knowledge changed becomes ``needs_recheck``; it is
never moved to other lines or to a new definition with the same name.
"""
from __future__ import annotations

import ast
import io
import re
import tokenize
import unicodedata
from pathlib import PurePosixPath
from typing import Any

from . import domain_knowledge, knowledge, sources

MAX_RELATIONS = 500
MAX_UNRESOLVED = 100
MAX_PATHS = 100
# Text that cannot contain code, so leaving it out hides no caller.
_DOCUMENT_SUFFIXES = {".md", ".markdown", ".rst", ".txt"}
_STATES = ("confirmed", "needs_recheck", "inferred")


def _analyzed_suffix(suffix: str) -> bool:
    # The symbol index reads Python only under lowercase suffixes, so a file
    # such as ``a.PY`` is reported as not analyzed.
    return suffix.casefold() in _DOCUMENT_SUFFIXES or suffix in {".py", ".pyi"}
_LIMITS = [
    "Python definitions and one step of static references are analysed.",
    "A confirmed definition contains approved evidence. Nobody has approved that it enforces the rule.",
    "Attribute calls, dynamic calls and other languages are not resolved.",
    "Of other names, only imports and simple module-level assignments (a = b, a = m.b) are reported.",
    "Callers that reach a definition through a wrapper function, partial(...), a decorator, a conditional "
    "expression, a tuple assignment, :=, a container, a class attribute, a local name or a module passed as a "
    "value are neither followed nor listed, even when scope_complete is true.",
    "Evidence that no single definition holds is linked to none. It keeps the scope incomplete for its own file "
    "and for files that use a name from it, not for others.",
]


def _name(value: str) -> str:
    return unicodedata.normalize("NFC", value).casefold()


def _short(value: str) -> str:
    """Show a short name. Longer text may quote a person, so give its digest."""
    if len(value) <= 100 and "\n" not in value:
        return value
    return "sha256:" + domain_knowledge._digest(value)


def _query(payload: Any) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Trace query must be an object")
    shape = set(payload) - {"repository"}
    if (shape not in ({"id"}, {"label"}, {"label", "context"}, {"paths"}, {"symbol"}, {"symbol", "path"})
            or any(not isinstance(v, str) or not v.strip() or len(v) > 4000
                   for k, v in payload.items() if k != "paths")):
        raise ValueError("Trace needs an id, a label, paths or a symbol")
    paths = payload.get("paths", [payload["path"]] if "path" in payload else [])
    if (not isinstance(paths, list) or len(paths) > MAX_PATHS or ("paths" in payload and not paths)
            or any(not isinstance(p, str) or not sources._safe_relative_path(p) for p in paths)):
        raise ValueError("Trace paths must be repository-relative")
    return dict(payload, paths=sorted(set(paths)))


def _mark(definitions: list[dict], text: str, nodes: list[ast.AST] | None) -> list[dict]:
    """Add the lines that belong to each definition, because the index keeps fewer.

    ``assignment`` is the whole statement of a module variable. ``extent`` also
    holds the decorators and the comment lines directly above, at the same indent.
    """
    if not nodes:
        return definitions
    comments = {t.start[0]: t.start[1] for t in tokenize.generate_tokens(io.StringIO(text).readline)
                if t.type == tokenize.COMMENT and not t.line[:t.start[1]].strip() and not t.string.startswith("#!")}

    def extent(node: ast.AST) -> tuple[int, int]:
        start = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))])
        while comments.get(start - 1) == node.col_offset:
            start -= 1
        return start, node.end_lineno

    blocks = {(d["line"], d["name"]): d for d in definitions if d["kind"] in {"class", "function"}}
    top = {(d["line"], d["name"]): d for d in definitions if d["kind"] == "variable" and not d["scope"]}
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            item = blocks.get((node.lineno, node.name))
            if item:
                item["extent"] = extent(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                for name in ast.walk(target):
                    item = top.get((getattr(name, "lineno", None), getattr(name, "id", None)))
                    if item and isinstance(name.ctx, ast.Store):
                        item.update(assignment=(node.lineno, node.end_lineno), extent=extent(node))
    return definitions


def _lines(definition: dict) -> tuple[int, int]:
    return definition.get("assignment") or (definition["line"], definition["end_line"])


def _holders(definitions: list[dict], start: int, end: int) -> list[dict]:
    """Return the smallest class or function that holds the lines, or every module variable that does.

    Several names can share one assignment. Its lines then belong to none of them alone.
    """
    def size(item: dict) -> int:
        first, last = item.get("extent") or _lines(item)
        return last - first if first <= start and end <= last else -1

    around = [d for d in definitions if size(d) >= 0]
    blocks = [d for d in around if d["kind"] in {"class", "function"}]
    if blocks:
        return [min(blocks, key=lambda d: (size(d), -d["line"], d["id"]))]
    return [d for d in around if d["kind"] == "variable" and not d["scope"]]


def _attribute(names: set[str]) -> re.Pattern:
    return re.compile(r"\.\s*(?:" + "|".join(map(re.escape, sorted(names))) + r")\b")


class _Source:
    """The analysed commit, with its known gaps."""

    def __init__(self, repo: sources.Repository):
        self.repo = repo
        analysis = sources.analyze(repo, repo.revision)
        index = knowledge.build_symbol_index(analysis)
        self.text = {f["path"]: f["excerpt"] for f in analysis["files"]}
        self.gaps = {item["path"]: item["reason"] for item in index["omissions"]["details"]}
        self.references = index["references"]
        self.definitions: dict[str, list[dict]] = {}
        for item in index["definitions"]:
            if item["kind"] in {"class", "function", "variable"}:
                self.definitions.setdefault(item["path"], []).append(item)
        self.by_id = {d["id"]: d for items in self.definitions.values() for d in items}
        listing = sources.git_run(repo.root, "ls-tree", "-r", "-z", "--name-only", "--full-tree", repo.revision)
        self.tracked = {name.decode("utf-8", "replace") for name in listing.stdout.split(b"\0") if name}
        others: dict[str, int] = {}
        for path in self.text:
            suffix = PurePosixPath(path).suffix
            if not _analyzed_suffix(suffix):
                key = suffix.casefold() or "(none)"
                others[key] = others.get(key, 0) + 1
        dynamic = sum(r["resolution"] == "dynamic" for r in self.references)
        omitted = analysis["summary"]["omissions"]
        self.report = {
            "complete": not (omitted or index["omissions"]["counts"] or others or dynamic),
            "omitted_files": omitted, "python_omissions": index["omissions"]["counts"],
            "python_omitted_paths": sorted(self.gaps)[:MAX_UNRESOLVED],
            "other_languages": dict(sorted(others.items())), "dynamic_calls": dynamic,
        }
        # The index does not keep what an import or an assignment renames.
        self.renames: list[dict] = []
        renamed = set()
        for path in sorted(self.text):
            if not path.endswith((".py", ".pyi")) or path in self.gaps:
                continue
            nodes = sources.parse_python_ast(self.text[path], path)[1] or []
            _mark(self.definitions.get(path, []), self.text[path], nodes)
            top = {(d["line"], d["name"]): d["id"] for d in self.definitions.get(path, [])
                   if d["kind"] == "variable" and not d["scope"]}
            for node in nodes:
                if isinstance(node, ast.ImportFrom):
                    self.renames += [{"path": path, "line": node.lineno, "name": a.name, "import": True,
                                      "local": a.asname or a.name} for a in node.names]
                elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                    name = getattr(node.value, "id", getattr(node.value, "attr", None))
                    for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                        ident = top.get((target.lineno, getattr(target, "id", None)))
                        if name and ident:
                            self.renames.append({"path": path, "line": node.lineno, "name": name,
                                                 "import": False, "local": target.id})
                            renamed.add(ident)
        # A reference is settled only when it does not end at another name for something else.
        self.settled = self.by_id.keys() - renamed
        self.resolved = {(r["path"], r["name"]) for r in self.references if r["target_symbol"] in self.settled}
        self._old: dict[tuple[str, str], list[dict]] = {}
        self._users: dict[str, set[str]] = {}

    def path_state(self, path: str) -> str:
        if path not in self.tracked:
            return "not_in_commit"
        if path not in self.text:
            return "not_analyzed"
        if not _analyzed_suffix(PurePosixPath(path).suffix):
            return "language_not_analyzed"
        return self.gaps.get(path, "analyzed")

    def names_of(self, name: str) -> set[str]:
        """Return the name and every other name that imports and module-level assignments give it, over several modules."""
        names, before = {name}, 0
        while len(names) != before:
            before = len(names)
            names |= {i["local"] for i in self.renames if i["name"] in names}
        return names

    def old_symbol(self, evidence: dict) -> str | None:
        """Name the definition that held the evidence in its own revision."""
        if not evidence["path"].endswith((".py", ".pyi")):
            return None
        key = (evidence["revision"], evidence["path"])
        if key not in self._old:
            blob = sources.read_pinned_blob(self.repo, *key)
            text = blob["content"][:sources.MAX_EXCERPT_CHARS]
            self._old[key] = _mark(knowledge.build_symbol_index({"revision": key[0], "files": [{
                "path": key[1], "blob": blob["blob"], "excerpt": text,
                "excerpt_truncated": len(text) < len(blob["content"])}]})["definitions"],
                text, sources.parse_python_ast(text, key[1])[1])
        found = _holders(self._old[key], evidence["start"], evidence["end"])
        return found[0]["qualified_name"] if len(found) == 1 else None

    def users(self, path: str) -> set[str]:
        """Return the files that may use any definition of this file, and the file itself.

        Evidence can only be linked to a definition of its own file. A file that
        uses no name from there, resolved or not, cannot be a caller of it.
        """
        if path not in self._users:
            own = [d for d in self.definitions.get(path, []) if d["kind"] != "variable" or not d["scope"]]
            ids = {d["id"] for d in own}
            names = set().union(*(self.names_of(d["name"]) for d in own))
            found = {path} | {r["path"] for r in self.references if r["target_symbol"] in ids
                              or r["name"] in names and r["target_symbol"] not in self.settled}
            found |= {i["path"] for i in self.renames if i["import"] and i["name"] in names
                      and (i["path"], i["local"]) not in self.resolved}
            if names:
                attribute = _attribute(names)
                found |= {p for p in self.text if sources.is_python_path(p) and attribute.search(self.text[p])}
            self._users[path] = found
        return self._users[path]

    def evidence_change(self, evidence: dict) -> str | None:
        """Say how the evidence differs from the pinned commit, or None."""
        if not domain_knowledge._stale(self.repo, evidence):
            return None
        if evidence["path"] not in self.tracked:
            return "path_missing"
        try:
            blob = sources.read_pinned_blob(self.repo, self.repo.revision, evidence["path"])
        except sources.SourceError:
            return "path_not_readable"
        lines = blob["content"].splitlines(keepends=True)[evidence["start"] - 1:evidence["end"]]
        same = domain_knowledge._unix_newlines("".join(lines)).rstrip("\n") == evidence["quote"].rstrip("\n")
        return "file_changed" if same else "evidence_lines_changed"


class _Tracer:
    def __init__(self, source: _Source, graph: dict):
        self.source = source
        self.nodes = {n["id"]: n for n in graph["nodes"]}
        self.edges = graph["edges"]
        self.relations: dict[str, dict] = {}
        self.unresolved: dict[str, dict] = {}
        # Which business areas own a definition, and which names old links used.
        self.owners: dict[str, set[str]] = {}
        self.stale_symbols: dict[str, set[tuple[str, str]]] = {}
        self.confirmed: dict[str, list[dict]] = {}
        # Active knowledge whose code link is old. Its callers cannot be followed.
        self.stale_code: dict[str, list[str]] = {}
        # Active knowledge with current evidence that no single definition holds.
        self.unlinked: dict[str, list[str]] = {}
        for ident in sorted(self.nodes):
            self._evidence(self.nodes[ident])

    def _add(self, node: dict, kind: str, state: str, basis: str, *, location: dict | None = None,
             symbol: str | None = None, via: str | None = None, **extra: Any) -> dict:
        value = {"knowledge": node["id"], "context": _short(node["context"]), "kind": node["kind"],
                 "label": _short(node["label"]), "relation": kind, "state": state, "basis": basis,
                 "location": location, "symbol": symbol, "via": via, **extra}
        value["id"] = "trace:" + domain_knowledge._digest(value)[:24]
        return self.relations.setdefault(value["id"], value)

    def _unknown(self, reason: str, **where: Any) -> None:
        value = {"reason": reason, **where}
        self.unresolved.setdefault(domain_knowledge._digest(value), value)

    @staticmethod
    def _place(definition: dict) -> dict:
        start, end = _lines(definition)
        return {"path": definition["path"], "start": start, "end": end,
                "revision": definition["revision"], "blob": definition["blob"]}

    def _evidence(self, node: dict) -> None:
        withdrawn = node["status"] != "active"
        for _key, evidence in sorted(node["sources"].items()):
            if "path" not in evidence:
                self._add(node, "user_statement", "needs_recheck" if withdrawn else "confirmed",
                          "knowledge_withdrawn" if withdrawn else "approved_statement")
                continue
            place = {k: evidence[k] for k in ("path", "start", "end", "revision", "blob")}
            changed = "knowledge_withdrawn" if withdrawn else self.source.evidence_change(evidence)
            if changed:
                symbol = self.source.old_symbol(evidence)
                if not withdrawn and PurePosixPath(evidence["path"]).suffix.casefold() not in _DOCUMENT_SUFFIXES:
                    self.stale_code.setdefault(node["id"], []).append(evidence["path"])
                quote = self._add(node, "quoted_from", "needs_recheck", changed, location=place)
                if symbol:
                    self.stale_symbols.setdefault(node["id"], set()).add((evidence["path"], symbol))
                    self._add(node, "evidence_in_definition", "needs_recheck", changed,
                              location=place, symbol=symbol, via=quote["id"])
                continue
            quote = self._add(node, "quoted_from", "confirmed", "approved_evidence", location=place)
            if not evidence["path"].endswith((".py", ".pyi")):
                continue
            holders = _holders(self.source.definitions.get(evidence["path"], []), evidence["start"], evidence["end"])
            if len(holders) != 1:
                self.unlinked.setdefault(node["id"], []).append(evidence["path"])
                continue
            definition = holders[0]
            self.owners.setdefault(definition["id"], set()).add(_name(node["context"]))
            link = self._add(node, "evidence_in_definition", "confirmed", "evidence_range",
                             location=self._place(definition), symbol=definition["qualified_name"],
                             via=quote["id"], symbol_id=definition["id"])
            self.confirmed.setdefault(node["id"], []).append(link)

    def recheck(self, ident: str, paths: list[str] | None = None) -> None:
        """Name knowledge that may apply to these files, but whose code link is old or missing."""
        for path in self.unlinked.get(ident, []):
            if not paths or self.source.users(path) & set(paths):
                self._unknown("evidence_outside_definition", knowledge=ident, path=path)
        for path in self.stale_code.get(ident, []):
            self._unknown("knowledge_needs_recheck", knowledge=ident, path=path)

    def follow(self, node: dict, paths: list[str] | None = None) -> None:
        """Add the static references to each confirmed definition, and the gaps that touch these files."""
        source = self.source
        for evidence in node["sources"].values():
            path = evidence.get("path")
            if path is None or node["status"] != "active":
                continue
            state = source.path_state(path)
            if sources.is_python_path(path) and state not in {"analyzed", "not_in_commit"}:
                self._unknown(state, path=path)
        self.recheck(node["id"], paths)
        links = self.confirmed.get(node["id"], [])
        if not links:
            self._unknown("no_confirmed_definition", knowledge=node["id"])
        for link in links:
            name = link["symbol"].rsplit(".", 1)[-1]
            names = source.names_of(name)
            for item in source.references:
                where = {"path": item["path"], "start": item["line"], "end": item["line"],
                         "revision": item["revision"], "blob": item["blob"]}
                if item["target_symbol"] == link["symbol_id"]:
                    self._add(node, "referenced_by", "inferred", "python-static-reference",
                              location=where, symbol=item["scope"] or None, via=link["id"])
                elif item["name"] in names and item["target_symbol"] not in source.settled:
                    # Unresolved, or resolved only to an import or an assigned name.
                    self._unknown("unresolved_reference", path=item["path"], line=item["line"], symbol=name)
            direct = {(r["path"], r["name"]) for r in source.references if r["target_symbol"] == link["symbol_id"]}
            for item in source.renames:
                # An import that this file does not use may pass the name on to others.
                if item["import"] and item["name"] in names and (
                        item["path"], item["local"]) not in source.resolved | direct:
                    self._unknown("import_not_followed", path=item["path"], line=item["line"], symbol=name)
            attribute = _attribute(names)
            for path in sorted(source.definitions.keys() | {r["path"] for r in source.references}):
                for number, line in enumerate(source.text[path].splitlines(), 1):
                    if attribute.search(line):
                        self._unknown("attribute_reference", path=path, line=number, symbol=name)

    def related(self, ident: str) -> list[str]:
        """Add approved relations between knowledge entries; return active neighbours."""
        found = []
        for edge in self.edges:
            if edge["status"] != "active" or ident not in (edge["from"], edge["to"]):
                continue
            ends = [self.nodes[edge["from"]], self.nodes[edge["to"]]]
            active = all(n["status"] == "active" for n in ends)
            changed = [c for c in (self.source.evidence_change(e) for e in edge["sources"].values()
                                   if "path" in e) if c]
            basis = "knowledge_withdrawn" if not active else changed[0] if changed else "approved_relation"
            self._add(ends[0], "related_knowledge", "confirmed" if basis == "approved_relation" else "needs_recheck",
                      basis, to=ends[1]["id"], edge_kind=edge["kind"])
            if active:
                found.append(ends[1]["id"] if ends[0]["id"] == ident else ends[0]["id"])
        return sorted(set(found))

    def candidates(self, node: dict, paths: list[str] | None = None) -> int:
        """Add definitions that only share a name or text. Return those another area owns."""
        if node["status"] != "active":
            return 0
        source, other_area = self.source, set()
        linked = {link["symbol_id"] for link in self.confirmed.get(node["id"], [])}
        old_names = self.stale_symbols.get(node["id"], set())
        terms = {_name(t) for t in (node["label"], *node["aliases"]) if len(t.strip()) >= 2}
        for path in sorted(source.definitions) if paths is None else paths:
            definitions = source.definitions.get(path, [])
            found = {d["id"]: (d, "same_name") for d in definitions
                     if d["kind"] != "variable" and {_name(d["name"]), _name(d["qualified_name"])} & terms}
            for number, line in enumerate(source.text.get(path, "").splitlines(), 1):
                if any(t in _name(line) for t in terms):
                    for definition in _holders(definitions, number, number):
                        found.setdefault(definition["id"], (definition, "text_match"))
            for ident, (definition, basis) in found.items():
                if ident in linked or (path, definition["qualified_name"]) in old_names:
                    continue
                owners = self.owners.get(ident, set())
                if owners and _name(node["context"]) not in owners:
                    other_area.add(ident)
                    continue
                self._add(node, "name_candidate", "inferred", basis, location=self._place(definition),
                          symbol=definition["qualified_name"], symbol_id=ident)
        return len(other_area)


def _forward(tracer: _Tracer, node: dict) -> tuple[list[dict], int]:
    tracer.follow(node)
    other_area = tracer.candidates(node)
    neighbours = tracer.related(node["id"])
    for ident in neighbours:
        tracer.follow(tracer.nodes[ident])
    # A neighbour contributes its approved links and their references only.
    wanted = {node["id"], *neighbours}
    return [r for r in tracer.relations.values()
            if r["knowledge"] in wanted or r.get("to") == node["id"]], other_area


def _reverse(tracer: _Tracer, query: dict) -> tuple[list[dict], int, list[dict]]:
    source, symbol = tracer.source, query.get("symbol")
    if symbol is None:
        targets = [{"path": p, "state": source.path_state(p)} for p in query["paths"]]
        paths, chosen = query["paths"], None
    else:
        chosen = [d for d in source.by_id.values() if symbol in (d["name"], d["qualified_name"])
                  and (not query["paths"] or d["path"] in query["paths"])]
        chosen.sort(key=lambda d: (d["path"], d["line"], d["id"]))
        old = {path for names in tracer.stale_symbols.values() for path, name in names
               if name == symbol and (not query["paths"] or path in query["paths"])}
        paths = sorted({d["path"] for d in chosen} | set(query["paths"]) | old)
        targets = [dict(tracer._place(d), symbol=d["qualified_name"], state="analyzed") for d in chosen]
        if not chosen:
            targets = [{"symbol": symbol, "state": "not_found" if source.report["complete"]
                        else "not_found_in_analyzed_scope"}]
    other_area = 0
    for ident in sorted(tracer.nodes):
        tracer.recheck(ident, paths)
        if tracer.confirmed.get(ident):
            tracer.follow(tracer.nodes[ident], paths)
        other_area += tracer.candidates(tracer.nodes[ident], paths)

    def inside(relation: dict) -> bool:
        place = relation["location"]
        if place is None or place["path"] not in paths:
            return False
        # The lines of an old link mean nothing in this commit, so its file is enough.
        return chosen is None or relation["state"] == "needs_recheck" or any(
            d["path"] == place["path"] and _lines(d)[0] <= place["start"] and place["end"] <= _lines(d)[1]
            for d in chosen)

    keep = {r["id"]: r for r in tracer.relations.values() if inside(r)}
    direct = {r["knowledge"] for r in keep.values() if r["relation"] != "name_candidate"}
    for ident in sorted(direct):
        tracer.related(ident)
    for relation in list(tracer.relations.values()):
        if relation["relation"] == "related_knowledge" and {relation["knowledge"], relation["to"]} & direct:
            keep[relation["id"]] = relation
    # Show the whole path back to the approved evidence.
    pending = [r["via"] for r in keep.values() if r["via"]]
    while pending:
        step = tracer.relations[pending.pop()]
        if step["id"] not in keep:
            keep[step["id"]] = step
            if step["via"]:
                pending.append(step["via"])
    return list(keep.values()), other_area, targets


def run(repo: sources.Repository, payload: Any) -> dict:
    query = _query(payload)
    result: dict[str, Any] = {"revision": repo.revision, "relations": [], "unresolved": [], "limits": _LIMITS}
    if "repository" in query:
        origin = sources._github_origin(repo)
        if origin is None or "/".join(origin) != query["repository"].casefold():
            return dict(result, status="other_repository" if origin else "repository_not_identified")
    graph = domain_knowledge.committed(repo)
    result["knowledge_version"] = graph["history"][-1]["approval_digest"] if graph["history"] else None
    # Approved updates that are only staged are not part of the pinned commit.
    result["knowledge_uncommitted"] = sources.git_run(
        repo.root, "--literal-pathspecs", "diff-index", "--cached", "--quiet", repo.revision, "--",
        domain_knowledge.PATH, check=False).returncode != 0
    if not graph["history"]:
        return dict(result, status="knowledge_not_configured")
    node = None
    if "id" in query or "label" in query:
        if "id" in query:
            matches = [n for n in graph["nodes"] if n["id"] == query["id"]]
        else:
            matches = [n for n in graph["nodes"]
                       if _name(query["label"]) in map(_name, (n["label"], *n["aliases"]))
                       and _name(query.get("context", n["context"])) == _name(n["context"])]
        if not matches:
            return dict(result, status="knowledge_not_found")
        if len(matches) > 1:
            return dict(result, status="ambiguous", matches=[
                {"id": n["id"], "context": _short(n["context"]), "kind": n["kind"], "status": n["status"]}
                for n in matches[:MAX_RELATIONS]], omitted_matches=max(0, len(matches) - MAX_RELATIONS))
        node = matches[0]
    source = _Source(repo)
    tracer = _Tracer(source, graph)
    if node is not None:
        relations, other_area = _forward(tracer, node)
        result["targets"] = [{"knowledge": node["id"], "context": _short(node["context"]),
                              "state": node["status"]}]
        evidence_only = {"quoted_from", "user_statement"}
        found = any(r["relation"] not in evidence_only for r in relations)
        unresolved = list(tracer.unresolved.values())
    else:
        relations, other_area, result["targets"] = _reverse(tracer, query)
        found = bool(relations)
        shown = {t["path"] for t in result["targets"] if "path" in t}
        names = {t["symbol"].rsplit(".", 1)[-1] for t in result["targets"] if "symbol" in t}
        # Gaps that name no target are left to the report of the analysed scope.
        unresolved = [u for u in tracer.unresolved.values()
                      if u.get("path") in shown or u.get("symbol") in names
                      # These have no link to follow, so the target itself may be a caller.
                      or u["reason"] in {"knowledge_needs_recheck", "evidence_outside_definition"}]
    relations.sort(key=lambda r: (_STATES.index(r["state"]), r["knowledge"], r["relation"],
                                  (r["location"] or {}).get("path", ""),
                                  (r["location"] or {}).get("start", 0), r["id"]))
    unresolved.sort(key=lambda u: (u["reason"], u.get("path", ""), u.get("line", 0),
                                   u.get("symbol", ""), u.get("knowledge", "")))
    certain = (source.report["complete"] and not unresolved
               and all(t["state"] in {"analyzed", "active"} for t in result["targets"]))
    result.update({
        "status": "found" if found else "none_in_analyzed_scope" if certain else "unknown",
        # False means that more relations may exist, whatever the status says.
        "scope_complete": certain,
        "relations": relations[:MAX_RELATIONS],
        "omitted_relations": max(0, len(relations) - MAX_RELATIONS),
        "counts": {state: sum(r["state"] == state for r in relations) for state in _STATES},
        # Definitions that share the name but belong to another business area.
        "excluded_other_context": other_area,
        "unresolved": unresolved[:MAX_UNRESOLVED],
        "omitted_unresolved": max(0, len(unresolved) - MAX_UNRESOLVED),
        "analysis": source.report,
    })
    return result
