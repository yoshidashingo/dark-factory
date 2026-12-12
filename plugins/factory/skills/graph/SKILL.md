---
name: graph
description: Query evidence in a factory run's pinned source graph.
---

# Query the source graph

Use the graph query command to find committed source files and their evidence edges in the selected run's pinned graph. Use graph export when the user needs the reviewed graph as deterministic JSON metadata. Do not present uncommitted files as graph evidence.

## Run the CLI

For Claude Code, use the expanded `${CLAUDE_PLUGIN_ROOT}` as the plugin root. For Codex, resolve the absolute path of this loaded `SKILL.md` and use `Path(skill_md).resolve().parents[2]`. Invoke `python3 <plugin-root>/bin/factory`; do not look for the executable under the target repository. Pass arguments as separate argv items (or quote each shell argument).

The target repository, 32-character run ID, and search term are required:

```text
python3 <plugin-root>/bin/factory graph query --repo <target-repository> --run <run-id> <term>
```

Summarize the matching paths, pinned revision, and supporting evidence edges. If the graph has no relevant evidence, report that limitation instead of inferring a relationship.

## Provenance and graph versions

New graphs use graph schema version 2. Query results expose `graph_schema_version: 2` and may include `evidence.provenance` with only these method/classification pairs:

- `python-import`: `INFERRED`
- `markdown-link`: `EXTRACTED`
- `markdown-directory-index`: `INFERRED`
- `markdown-wiki-path`: `EXTRACTED`
- `markdown-wiki-resolution`: `INFERRED`

`markdown-wiki-path` is `EXTRACTED` when a path with a Markdown extension resolves exactly relative to the linking file. `markdown-wiki-resolution` is `INFERRED` when an extensionless path has one candidate, or when an exact relative path misses and a bare filename has one match. An unresolved or ambiguous name produces no edge. The supported wiki syntax is limited to file links such as `[[path]]`, `[[path|alias]]`, and `[[path#fragment]]`; aliases and fragments map to the whole file. For legacy graphs, query keeps its original result shape and omits `graph_schema_version`, while export reports `graph_schema_version: 1`. Neither adds provenance that was not saved with the graph.

## Export reviewed graph metadata

```text
python3 <plugin-root>/bin/factory graph export --repo <target-repository> --run <run-id>
```

Export prints JSON schema version 1 and the underlying `graph_schema_version` (1 or 2). It includes the run ID, pinned revision, typed graph counts, node IDs/kinds/relative paths/blob IDs/sizes, and edge IDs/kinds/endpoints/pinned locations with allowlisted provenance when present. It omits source excerpts, evidence text, issue/user/model fields, producer details, and other artifact fields. It requires the run's graph stage to have passed its approved chain and to match the pinned revision.
