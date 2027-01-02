---
name: issue
description: Bind an exact issue to an existing factory run and optionally resume it.
---

# Bind an issue to a factory run

Use this command to bind only the exact issue reference supplied by the user. A local JSON fixture is allowed only when the user supplied it. The CLI validates the reference before changing run state and enforces downstream gates.

## Run the CLI

For Claude Code, use the expanded `${CLAUDE_PLUGIN_ROOT}` as the plugin root. For Codex, resolve the absolute path of this loaded `SKILL.md` and use `Path(skill_md).resolve().parents[2]`. Invoke `python3 <plugin-root>/launcher/factory`; do not look for the executable under the target repository. Pass arguments as separate argv items (or quote each shell argument).

The target repository, existing run ID, and exact issue reference are required. To bind without running more stages, run:

```text
python3 <plugin-root>/launcher/factory issue --repo <target-repository> --run <run-id> --issue <exact-issue-reference>
```

Add `--issue-fixture <path>` only for a user-supplied local fixture. To resume, add `--through <stage>`; this executes stages and requires explicit authorization to send bounded stage data to the model of the selected runtime: Codex by default, or Claude when the command has `--agent-runtime claude-code` or the environment selects it. `FACTORY_AGENT_RUNTIME` decides when it is not empty; only otherwise does the older name `DARK_FACTORY_AGENT_RUNTIME` count. Name that recipient when you ask for consent. Add the option only when the user chooses Claude Code. If the selected CLI is missing or fails, report it and let the user choose; never switch runtimes on your own. Before using Claude Code, tell the user not to use it where an organization-managed Claude Code hook runs, because the hook can receive the request. Check whether the user has already authorized that transfer; ask only if authorization is absent, and do not ask twice. The first resumable stage is `graph`; preview or later also requires an approved operator-authored `--recipe <path>`. You may draft a recipe only when the user explicitly asks, and must get approval before executing it.

Do not infer or search for a replacement issue if lookup fails. Report whether the issue was bound or the run resumed, the completed stage, and any recorded stop gate. Stop on lookup failure or a blocked gate.

If resuming through requirements pauses for a material clarification, stop the stage loop and present one question with its options and recommendation; the recommended option is listed first. For a conflict, show both cited sources and opposing claims. The user chooses an option ID or writes free text. Saving the answer is a human gate: `clarify answer` shows a one-time code on the user's own interactive terminal and refuses to save without it. Do not run it yourself or try to supply the code; give the user the command below to run in their own terminal, then resume only after they confirm the answer was saved. Use the full run-bound commands:

```text
python3 <plugin-root>/launcher/factory clarify show --repo <target-repository> --run <run-id>
cat <private-answer-file> | python3 <plugin-root>/launcher/factory clarify answer --repo <target-repository> --run <run-id> --question <question-id>
```

The answer command reads stdin, requires the user's terminal confirmation, makes no model call, and grants no permissions. For a scoped self-host run, include its same `--recipe <path> --self-host-grant <absolute-path>` on both commands. Resume the original target automatically with `python3 <plugin-root>/launcher/factory start --repo <target-repository> --run <run-id> --through <original-target> --allow-model-data`, retaining the same recipe and grant flags when applicable and omitting `--issue` because the issue is already bound. If the run uses `--agent-runtime claude-code`, repeat that option on every command that has `--allow-model-data`. After requirements passes independent review, the CLI continues through that authorized target. Minor uncertainties are recorded as assumptions.

After a BLOCK of `requirements`, `spec` or `implement`, Factory repairs and reviews again by itself: up to three attempts per stage, each making separate worker and reviewer requests to the model of the selected runtime. Include this when you ask for consent. `--no-auto-repair` stops at a BLOCK instead. A run does not save that choice, so repeat `--no-auto-repair` on every command that resumes a run started with it, also after a clarification. A plain rerun of a stage that was blocked earlier repairs it or records why it stops. When repair stops, report the message and do not add a retry reason yourself.

If a command stops with `storage_migration_required`, explain that the repository still has the storage layout of 0.17.0 or earlier. Run `python3 <plugin-root>/launcher/factory storage migrate --repo <target-repository>` only when the user asks for it; it moves the files to `codekb/` and stages them without committing.
