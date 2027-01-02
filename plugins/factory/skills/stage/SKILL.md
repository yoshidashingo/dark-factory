---
name: stage
description: Run one factory stage on a gated run in a target Git repository.
---

# Run one factory stage

Use the factory CLI to request exactly one stage. The CLI enforces the stage order, independent review, and other run gates. Never edit run state or bypass a blocked or pending gate.

## Run the CLI

For Claude Code, use the expanded `${CLAUDE_PLUGIN_ROOT}` as the plugin root. For Codex, resolve the absolute path of this loaded `SKILL.md` and use `Path(skill_md).resolve().parents[2]`. Invoke `python3 <plugin-root>/launcher/factory`; do not look for the executable under the target repository. Pass arguments as separate argv items (or quote each shell argument).

The target repository and a known run ID are required except that `analyze` can create a run when `--run` is omitted. The command requires `--allow-model-data`, which permits bounded stage data to be sent to the model of the selected runtime: Codex by default, or Claude when the command has `--agent-runtime claude-code` or the environment selects it. `FACTORY_AGENT_RUNTIME` decides when it is not empty; only otherwise does the older name `DARK_FACTORY_AGENT_RUNTIME` count. Name that recipient when you ask for consent. Add the option only when the user chooses Claude Code. If the selected CLI is missing or fails, report it and let the user choose; never switch runtimes on your own. Before using Claude Code, tell the user not to use it where an organization-managed Claude Code hook runs, because the hook can receive the request. Check whether the user has already explicitly authorized that data transfer; ask only if authorization is absent, and do not ask twice.

Run:

```text
python3 <plugin-root>/launcher/factory stage <stage> --repo <target-repository> --run <run-id> --allow-model-data
```

`<stage>` must be one of `analyze`, `graph`, `requirements`, `spec`, `implement`, `preview`, `verify`, or `report`. Omit `--run` only for `analyze`. For `preview`, pass the user's operator-authored recipe using `--recipe <path>`; do not invent a recipe.

Report the stage result, review verdict, checks, and any stop reason from the CLI. If a gate is blocked or pending, stop and report it; do not retry by changing run state or moving to a later stage. Factory makes its own repair attempts, described below; do not add more.

If the status includes `stop_gate.next_action`, use its bounded guidance. Operator and rollback approvals are human gates: `approval approve` requires a one-time code typed on the user's own interactive terminal, so never run it yourself or try to supply the code. Give the user the command, with a concrete rollback plan on stdin when required, to run in their own terminal. Unresolved change-risk coverage cannot be waived by approval; resolve the listed omissions and regenerate the bound report and reviews.

When `requirements` returns `waiting_for_clarification`, do not retry or start a downstream stage. Run `python3 <plugin-root>/launcher/factory clarify show --repo <target-repository> --run <run-id>` and present the single material question. The recommended option appears first; show the rationale and, for conflicts, both source labels and opposing claims. The user chooses an option ID or writes free text. Saving the answer is a human gate: `clarify answer` shows a one-time code on the user's own interactive terminal and refuses to save without it. Do not run it yourself or try to supply the code; give the user the command below to run in their own terminal, then resume only after they confirm the answer was saved. The answer is read from stdin, never from an argument:

```text
cat <private-answer-file> | python3 <plugin-root>/launcher/factory clarify answer --repo <target-repository> --run <run-id> --question <question-id>
```

For a scoped self-host run, include its same `--recipe <path> --self-host-grant <absolute-path>` on clarification commands. Answering is local and does not grant permissions. Resume this stage with `--allow-model-data`; the requirements worker reconsiders the answer and either asks one next question or creates requirements for independent review. If this was a `start` or `issue` run through a later target, resume with the same `start --run --through <original-target> --allow-model-data` flags instead; after requirements review passes, continue automatically through that target without rebinding or triaging the issue. If the run uses `--agent-runtime claude-code`, repeat that option on every command that has `--allow-model-data`. An unanswered question gates every stage without consuming an attempt.

After a BLOCK of `requirements`, `spec` or `implement`, Factory repairs and reviews again by itself: up to three attempts per stage, each making separate worker and reviewer requests to the model of the selected runtime. Include this when you ask for consent. `--no-auto-repair` stops at a BLOCK instead. A run does not save that choice, so repeat `--no-auto-repair` on every command that resumes a run started with it, also after a clarification. A plain rerun of a stage that was blocked earlier repairs it or records why it stops. When repair stops, report the message and do not add a retry reason yourself.

If a command stops with `storage_migration_required`, explain that the repository still has the storage layout of 0.17.0 or earlier. Run `python3 <plugin-root>/launcher/factory storage migrate --repo <target-repository>` only when the user asks for it; it moves the files to `codekb/` and stages them without committing.
