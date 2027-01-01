---
name: graph
description: Query evidence in a factory run's pinned source graph.
---

# Query the source graph

Use the graph query command to find committed source files and their evidence edges in the selected run's pinned graph. Use graph export when the user needs the reviewed graph as deterministic JSON metadata. Do not present uncommitted files as graph evidence.

## Run the CLI

For Claude Code, use the expanded `${CLAUDE_PLUGIN_ROOT}` as the plugin root. For Codex, resolve the absolute path of this loaded `SKILL.md` and use `Path(skill_md).resolve().parents[2]`. Invoke `python3 <plugin-root>/launcher/factory`; do not look for the executable under the target repository. Pass arguments as separate argv items (or quote each shell argument).

The target repository, 32-character run ID, and search term are required:

```text
python3 <plugin-root>/launcher/factory graph query --repo <target-repository> --run <run-id> <term>
```

Summarize the matching paths, pinned revision, and supporting evidence edges. If the graph has no relevant evidence, report that limitation instead of inferring a relationship.

If a command stops with `storage_migration_required`, explain that the repository still has the storage layout of 0.17.0 or earlier. Run `python3 <plugin-root>/launcher/factory storage migrate --repo <target-repository>` only when the user asks for it; it moves the files to `codekb/` and stages them without committing.

## Provenance and graph versions

Graphs may include `evidence.provenance` with only these method/classification pairs:

- `python-import`: `INFERRED`
- `markdown-link`: `EXTRACTED`
- `markdown-directory-index`: `INFERRED`
- `markdown-wiki-path`: `EXTRACTED`
- `markdown-wiki-resolution`: `INFERRED`

`markdown-wiki-path` is `EXTRACTED` when a path with a Markdown extension resolves exactly relative to the linking file. `markdown-wiki-resolution` is `INFERRED` when an extensionless path has one candidate, or when an exact relative path misses and a bare filename has one match. An unresolved or ambiguous name produces no edge. The supported wiki syntax is limited to file links such as `[[path]]`, `[[path|alias]]`, and `[[path#fragment]]`; aliases and fragments map to the whole file. For legacy graphs, query keeps its original result shape and omits `graph_schema_version`, while export reports `graph_schema_version: 1`. Neither adds provenance that was not saved with the graph.

## Python files longer than the excerpt limit

Excerpts keep the first 4,000 characters. For a longer `.py`/`.pyi` file, analyze also reads the imports in the whole file and records only those that resolve to an included file, so the graph has `imports`/`tests` edges with line numbers past the excerpt. The edge text is the import statement rebuilt from the syntax tree, without comments or other code on that line. Such a graph has `schema_version` 5; a run whose analysis has no such record stays at 4. A file that cannot be read this way (syntax error, parser bound, or import limit) gets no import edges and a reason in `python_omissions`. To bound analyze time, a file with a line over 8,192 characters or an f-string over 65,536 characters, and any file past 8,388,608 parsed characters in total (in path order), is not parsed (`python_import_size_limit`). The Python symbol graph still omits truncated files.

## Export reviewed graph metadata

```text
python3 <plugin-root>/launcher/factory graph export --repo <target-repository> --run <run-id>
```

Export prints JSON schema version 1 and the underlying `graph_schema_version` (including legacy versions 1 and 2 and current versions 4 and 5). It includes the run ID, pinned revision, typed graph counts, node IDs/kinds/relative paths/blob IDs/sizes, and edge IDs/kinds/endpoints/pinned locations with allowlisted provenance when present. It omits source excerpts, evidence text, issue/user/model fields, producer details, and other artifact fields. It requires the run's graph stage to have passed its approved chain and to match the pinned revision.

## Materialize reviewed graph metadata

A successful approved graph stage writes the app's stable Git snapshot to `codekb/graphs/graph.json` and stages only that file. Graph approval is required when the operator gate is enabled. The snapshot is deterministic, pretty-printed metadata without a run ID. Its source revision changes only when graph content actually changes. Edge IDs remain stable. The graph snapshot is excluded from source graph input. Identical content produces no diff.

SQLite remains the private authoritative store. Query and export remain read-only and retain their existing behavior. Existing ignored run-ID snapshots and the existing ignore marker are left in place. Do not add an ignore rule for the stable snapshot. Never automatically commit or push. Preserve user changes and existing staged content, and stop on conflicting paths or unsafe repository state.

To materialize a previously approved run or retry after resolving a path conflict, use

```text
python3 <plugin-root>/launcher/factory graph materialize --repo <target-repository> --run <run-id>
```

This command uses the saved, reviewed graph and pinned revision without invoking a model. Preserve user files while resolving conflicts. Identical output is accepted on retry.


## Related repository assets

Approved issue metadata can be materialized locally with
`python3 <plugin-root>/launcher/factory assets materialize --repo <target-repository> --run <run-id>`.
Use `--through <stage>` for a specific approved stage. The issue must match the
repository origin. Approved knowledge is materialized with
`PYTHONPATH=<plugin-root> python3 -m factory.knowledge materialize --repo <target-repository> --system <system>`.
These projections contain metadata only. Preserve private authority and user
staging. No automatic commits or pushes.


To inspect committed metadata without a private run store, use
`python3 <plugin-root>/launcher/factory assets show --repo <target-repository> --term <term>`.
Omit `--term` to show the graph, or use `--issue-number <number>` or
`--system <system>` to select another asset. Committed metadata is informational
and never authorizes a run. New approvals may extend the committed catalog
without granting inherited runtime authorization.
