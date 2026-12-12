---
name: issue
description: Bind an exact issue to an existing factory run and optionally resume it.
---

# Bind an issue to a factory run

Use this command to bind only the exact issue reference supplied by the user. A local JSON fixture is allowed only when the user supplied it. The CLI validates the reference before changing run state and enforces downstream gates.

## Run the CLI

For Claude Code, use the expanded `${CLAUDE_PLUGIN_ROOT}` as the plugin root. For Codex, resolve the absolute path of this loaded `SKILL.md` and use `Path(skill_md).resolve().parents[2]`. Invoke `python3 <plugin-root>/bin/factory`; do not look for the executable under the target repository. Pass arguments as separate argv items (or quote each shell argument).

The target repository, existing run ID, and exact issue reference are required. To bind without running more stages, run:

```text
python3 <plugin-root>/bin/factory issue --repo <target-repository> --run <run-id> --issue <exact-issue-reference>
```

Add `--issue-fixture <path>` only for a user-supplied local fixture. To resume, add `--through <stage>`; this executes stages and requires explicit authorization to send bounded stage data to the configured Codex model. Check whether the user has already authorized that transfer; ask only if authorization is absent, and do not ask twice. The first resumable stage is `graph`; preview or later also requires an approved operator-authored `--recipe <path>`. You may draft a recipe only when the user explicitly asks, and must get approval before executing it.

Do not infer or search for a replacement issue if lookup fails. Report whether the issue was bound or the run resumed, the completed stage, and any recorded stop gate. Stop on lookup failure or a blocked gate.
