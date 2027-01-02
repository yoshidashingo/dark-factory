---
name: start
description: Start or resume a gated factory run in a target Git repository.
---

# Start a factory run

Use the factory CLI to create or resume a run. With no issue supplied, the default start runs `analyze` and `graph`, then pauses at `requirements` for an exact issue. Never invent an issue, skip a gate, or claim that a paused run completed.

## Run the CLI

For Claude Code, use the expanded `${CLAUDE_PLUGIN_ROOT}` as the plugin root. For Codex, resolve the absolute path of this loaded `SKILL.md` and use `Path(skill_md).resolve().parents[2]`. Invoke `python3 <plugin-root>/launcher/factory`; do not look for the executable under the target repository. Pass arguments as separate argv items (or quote each shell argument), including paths supplied by the user.

Use the user's target repository path. If it is not stated, use the active workspace only when it is clearly the intended target; otherwise ask. This command requires `--allow-model-data`, which permits bounded stage data to be sent to the model of the selected runtime: Codex by default, or Claude when the command has `--agent-runtime claude-code` or the environment selects it. `FACTORY_AGENT_RUNTIME` decides when it is not empty; only otherwise does the older name `DARK_FACTORY_AGENT_RUNTIME` count. Name that recipient when you ask for consent. Add the option only when the user chooses Claude Code. If the selected CLI is missing or fails, report it and let the user choose; never switch runtimes on your own. Before using Claude Code, tell the user not to use it where an organization-managed Claude Code hook runs, because the hook can receive the request. Check whether the user has already explicitly authorized that data transfer; ask only if authorization is absent, and do not ask twice.

Run:

```text
python3 <plugin-root>/launcher/factory start --repo <target-repository> --allow-model-data
```

Pass `--run <32-character-run-id>` only to resume a known run. Pass `--issue <exact-issue-reference>` only when the user supplied that exact issue, and `--issue-fixture <path>` only when using a supplied local fixture. `--through <stage>` bounds execution; use `--recipe <path>` when proceeding through preview or later. Do not construct or modify a recipe on the user's behalf.

Report the CLI's run ID, completed stage, paused gate, and any diagnostic. If it pauses for an issue, explain that the run is waiting for an exact issue reference; leave it paused until the user supplies one.

After a BLOCK of `requirements`, `spec` or `implement`, Factory repairs and reviews again by itself: up to three attempts per stage, each making separate worker and reviewer requests to the model of the selected runtime. Include this when you ask for consent. `--no-auto-repair` stops at a BLOCK instead. A run does not save that choice, so repeat `--no-auto-repair` on every command that resumes a run started with it, also after a clarification. A plain rerun of a stage that was blocked earlier repairs it or records why it stops. When repair stops, report the message and do not add a retry reason yourself.

If a command stops with `storage_migration_required`, explain that the repository still has the storage layout of 0.17.0 or earlier. Run `python3 <plugin-root>/launcher/factory storage migrate --repo <target-repository>` only when the user asks for it; it moves the files to `codekb/` and stages them without committing.

## Repositories without code

If `start` returns `starter_files` (with `initial_commit_required`, or for a repository whose only committed file is `README.md`), show the missing files and offer to list them:

```text
python3 <plugin-root>/launcher/factory scaffold --repo <target-repository> --language <python|node|none>
```

Without `--apply` the command writes nothing, so you may run it. Ask the user for the language; add `--manifest`, `--ci` or `--license mit --license-holder <name>` only when the user chooses them. Never run it with `--apply` and never try to supply the confirmation code: give the user the full command to run in their own terminal. After that the user reviews and commits the files, and you start a new run. Do not resume the earlier run, which stays on its old commit.

## Requirements clarification

The requirements worker may pause the run for one material behavior, acceptance, product-permission, or conflicting-evidence question. When the result is `waiting_for_clarification`, stop the stage sequence and run:

```text
python3 <plugin-root>/launcher/factory clarify show --repo <target-repository> --run <run-id>
```

Present the one saved question, its options, recommendation and rationale. The recommended option appears first. For a conflict, show both cited sources and their opposing claims. The user chooses an option ID or writes free text. Saving the answer is a human gate: `clarify answer` shows a one-time code on the user's own interactive terminal and refuses to save without it. Do not run it yourself or try to supply the code; give the user the command below to run in their own terminal, then resume only after they confirm the answer was saved. The answer is read from stdin, never from a command argument; the command saves it locally and does not call a model or grant permissions.

Use the full run-bound commands; for example:

```text
python3 <plugin-root>/launcher/factory clarify show --repo <target-repository> --run <run-id>
cat <private-answer-file> | python3 <plugin-root>/launcher/factory clarify answer --repo <target-repository> --run <run-id> --question <question-id>
```

For a scoped self-host run, include its same `--recipe <path> --self-host-grant <absolute-path>` on both clarification commands.

Resume the original start command with the same `--through` target and existing model-data consent, omitting `--issue` because the exact issue is already bound. If the run uses `--agent-runtime claude-code`, repeat that option on every command that has `--allow-model-data`. This resumes requirements, then continues automatically through the authorized target after independent review passes:

```text
python3 <plugin-root>/launcher/factory start --repo <target-repository> --run <run-id> --through <original-target> --allow-model-data
```

Keep the original recipe and self-host grant flags when applicable; preview or later still requires the same operator-authored recipe. If the requirements worker asks another material question, repeat the one-question handoff. Otherwise let independent review pass and the CLI continue. Minor uncertainties are recorded as assumptions and do not pause the run.
