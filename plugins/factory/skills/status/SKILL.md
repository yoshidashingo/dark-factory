---
name: status
description: Show safe status and gate information for a factory run.
---

# Check factory run status

Use the status command for a read-only summary of a known run. It reports the run state, stages, attempts, reviews, checks, branch or commit metadata, and a stop gate when present; it does not expose stage artifacts or issue bodies.

## Run the CLI

For Claude Code, use the expanded `${CLAUDE_PLUGIN_ROOT}` as the plugin root. For Codex, resolve the absolute path of this loaded `SKILL.md` and use `Path(skill_md).resolve().parents[2]`. Invoke `python3 <plugin-root>/bin/factory`; do not look for the executable under the target repository. Pass arguments as separate argv items (or quote each shell argument).

The target repository and 32-character run ID are required:

```text
python3 <plugin-root>/bin/factory status --repo <target-repository> --run <run-id>
```

Report the returned status and any explicit error. Do not treat missing status fields as proof that an external integration succeeded.
