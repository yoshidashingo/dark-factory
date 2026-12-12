---
name: start
description: Start or resume a gated factory run in a target Git repository.
---

# Start a factory run

Use the factory CLI to create or resume a run. With no issue supplied, the default start runs `analyze` and `graph`, then pauses at `requirements` for an exact issue. Never invent an issue, skip a gate, or claim that a paused run completed.

## Run the CLI

For Claude Code, use the expanded `${CLAUDE_PLUGIN_ROOT}` as the plugin root. For Codex, resolve the absolute path of this loaded `SKILL.md` and use `Path(skill_md).resolve().parents[2]`. Invoke `python3 <plugin-root>/bin/factory`; do not look for the executable under the target repository. Pass arguments as separate argv items (or quote each shell argument), including paths supplied by the user.

Use the user's target repository path. If it is not stated, use the active workspace only when it is clearly the intended target; otherwise ask. This command requires `--allow-model-data`, which permits bounded stage data to be sent to the configured Codex model. Check whether the user has already explicitly authorized that data transfer; ask only if authorization is absent, and do not ask twice.

Run:

```text
python3 <plugin-root>/bin/factory start --repo <target-repository> --allow-model-data
```

Pass `--run <32-character-run-id>` only to resume a known run. Pass `--issue <exact-issue-reference>` only when the user supplied that exact issue, and `--issue-fixture <path>` only when using a supplied local fixture. `--through <stage>` bounds execution; use `--recipe <path>` when proceeding through preview or later. Do not construct or modify a recipe on the user's behalf.

Report the CLI's run ID, completed stage, paused gate, and any diagnostic. If it pauses for an issue, explain that the run is waiting for an exact issue reference; leave it paused until the user supplies one.
