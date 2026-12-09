---
name: graph
description: Query evidence in a factory run's pinned source graph.
---

# Query the source graph

Use the graph query command to find committed source files and their evidence edges in the selected run's pinned graph. Do not present uncommitted files as graph evidence.

## Run the CLI

Resolve the absolute path of this loaded `SKILL.md`. Set the plugin root to `Path(skill_md).resolve().parents[2]`, the directory containing `plugin.json`. Invoke `python3 <plugin-root>/bin/factory`; do not look for the executable under the target repository. Pass arguments as separate argv items (or quote each shell argument).

The target repository, 32-character run ID, and search term are required:

```text
python3 <plugin-root>/bin/factory graph query --repo <target-repository> --run <run-id> <term>
```

Summarize the matching paths, pinned revision, and supporting evidence edges. If the graph has no relevant evidence, report that limitation instead of inferring a relationship.
