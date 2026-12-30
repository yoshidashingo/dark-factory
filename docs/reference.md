# Reference

English • [日本語](reference-ja.md)

Commands, stop codes, files to list in `regression_paths`, plugin notes, the places Factory writes to and where the code is. For everyday use, see the [README](../README.md).

## Commands

`python3 plugins/factory/bin/factory <command> --help` shows the options.

| Command | What it does |
| --- | --- |
| `workflow` | Show the stage and gate definitions |
| `start` | Create or resume a run and go to the stage you name |
| `stage` | Run one stage |
| `issue` / `issue-release` | Bind an Issue to a run / release an Issue hold |
| `status` | Show a run's state |
| `clarify` | Show and answer a requirements question |
| `approval` / `expectations` | Operator approval / fix expected results before implementation |
| `requirement-evidence` | Read the candidate requirements of a blocked attempt |
| `serve` | Open a verified preview |
| `graph` | Query, export and publish the source graph |
| `codekb` | Draft, show, save, check freshness and check candidates |
| `domain` | Manage domain knowledge and propose Issue splits |
| `queue` | Process several Issues in order |
| `assets` | Read and publish committed metadata |
| `storage` | Migrate from the old storage layout |
| `interventions` / `retrospective` / `improvement` | Record human operations, look back, track improvements |
| `delivery` | Delivery receipts |
| `self-host` | Inspect the self-host runner |

## Error and stop codes

These are the main codes. A command error appears in `reason_code` or `error`; a stopped run shows `stop_gate.reason` in `status`. When the output has a `next_action`, follow it.

| Code | Meaning and action |
| --- | --- |
| `storage_migration_required` | Storage from 0.17.0 or earlier is present. Run `factory storage migrate --repo <app>` |
| `snapshot_capacity_exceeded` | More than 2,000 tracked files or 16 MiB. Reduce them and start a new run ([#164](https://github.com/yoshidashingo/dark-factory/issues/164)) |
| `sensitive_path` | The name or content of a committed file matches the credential check ([what to do](runtime-controls.md#files-that-stop-source-analysis)) |
| `initial_commit_required` | The repository has no commit. Create the first one |
| `unborn_branch` | Other branches or the history have commits, but the current branch has none. Switch to a branch that does, or create its first commit |
| `asset_publication_failed` | There are three main causes: `codekb/graphs/graph.json` was unstaged and left there, it was edited by hand, or `codekb/` is in `.gitignore`. If it is in `.gitignore`, remove it from there first. To keep the content as Factory made it, run `git add codekb/graphs` and commit. To discard it, run `git add codekb/graphs && git restore --staged --worktree codekb/graphs`, which returns it to the last commit. Then rerun the stage |
| `unsupported_platform` | Not macOS, Linux or WSL |
| `agent_runtime_unavailable` | The model CLI cannot be used. Check its version, sign-in and connection ([#155](https://github.com/yoshidashingo/dark-factory/issues/155)) |
| `recipe_required` / `recipe_invalid` | The recipe is missing or refused. Read `recipe_error` and fix it. A new `start` reports `reason_code` `run_not_created` with `next_action` `correct_recipe_then_retry_start` |
| `issue_scope_incomplete` | The files declared by the Issue could not all be supplied. Fix the declaration or split the Issue |
| `review_blocked` / `spec_review_blocked` | A review failed. Fix the cause, then [rerun the stage](../README.md#rerun-a-stage-after-a-block) |
| `clarification_required` | Answer the question |
| `operator_approval_required` / `change_risk_approval_required` | A person's approval is needed |
| `change_risk_coverage_unresolved` | The impact could not be analyzed. Approval cannot waive it; fix the cause and start a new run |
| `stage_running` / `stage_lease_expired` | A stage is running, or its process stopped. Confirm it has ended, then rerun |
| `human_confirmation_required` | A person must run `codekb save`, `domain apply`, `interventions` or `improvement` in an interactive terminal. `approval`, `expectations`, `clarify answer`, `issue-release` and `queue abandon` report `error` `operation_failed` with `error_type` `HumanConfirmationError` |

`reason_code` from `codekb` commands:

| Code | Meaning and action |
| --- | --- |
| `model_timeout` | One call timed out. Raise `--agent-timeout` and run the same command |
| `time_limit_reached` | `--max-minutes` was reached. Follow the `stopped` line |
| `source_changed` / `store_changed` | The source or saved documents changed after the draft. Draft again |
| `draft_already_running` | The same draft is running elsewhere |
| `review_unread` | A review verdict could not be read. [Do not work around the stop](codekb.md#作成とレビュー) |
| `save_interrupted` | A save stopped partway ([recovery](codekb.md#保存の仕組み)) |
| `uncommitted_deletion` | Deletion of the nine documents is staged. Commit or restore it |
| `private_storage_unsafe` | A private folder has wrong permissions or is a link. Fix the permissions |

## How to read `status.acceptance_mapping`

It shows which tests cover each requirement.

| State | Meaning |
| --- | --- |
| `approved` | Approved |
| `proposed` | The specification was blocked, so this is not approved |
| `unevaluated` | Not evaluated, for example because there is no recipe |
| `unavailable` | Cannot be shown; see its `reason` |

## Files to list in `regression_paths`

Except for a change rated `low`, list every file that the change affects in `regression_paths` of the `acceptance` checks. If one is missing, the run stops before preview. The CLI error does not name the missing file. Look at `change_risk.affected_paths` in `status`. It shows at most 32 paths. With 33 to 256 affected files, `affected_paths_omitted` gives the number of the rest. With 257 or more, that number is too small. Listing a file that is not affected does not stop the run.

| State of the repository and the change | Files to list |
| --- | --- |
| Every file is Python or a document, and no code calls the functions below | The files to change, and the files that use them directly or through other files |
| At least one file is neither Python nor a document (including a file to create) | Every file except documents |
| Python code calls `eval`, `exec`, `importlib.import_module` or a similar function (even if the call does not load a module; [what is detected](change-risk.md#動的importの検出範囲), in Japanese) | Every file except documents |

A **document** is a file whose name ends in `.md`, `.markdown`, `.rst`, `.adoc` or `.txt`, except a `.txt` file whose name starts with `requirements` and `CMakeLists.txt`. `LICENSE`, `package.json` and `.gitignore` are not documents.

**Some files are not accepted.** If a file that the table above requires is committed but is not accepted, a code change stops before preview.

- A file whose path contains `*`, `?`, `[` or `]`. This includes files in a folder such as `[slug]` in Next.js.
- `.env.example`, `.env.sample` and `.env.template`. Leave these out of the commit.

**The limits** are 64 paths in one check and 512 in a recipe. Put the paths beyond 64 in another `acceptance` check.

### Files that stop the run even when the list is complete

If one of these is committed, a code change does not reach preview even when `regression_paths` is right.

| File | What happens |
| --- | --- |
| A symbolic link (such as `CLAUDE.md` pointing to `AGENTS.md`) or a submodule | A run with a recipe stops with `BranchError` |
| A file other than a document that is binary, not UTF-8 (such as a Shift_JIS CSV) or larger than 1 MiB (such as a large `package-lock.json`) | The change is rated `unknown` |
| A Python file that cannot be analyzed (for example, it has a syntax error, starts with a BOM, or uses a relative import of a missing module) | The change is rated `unknown` |
| 65 or more files over 4,000 characters, not counting documents | The change is rated `unknown` |

Approval cannot move `unknown` forward. `change_risk.omissions` in `status` gives only the reason and the count, not the names of the files.

## More on installing and updating the plugin

The install and update commands are in the [README](../README.md#use-it-from-claude-code-or-codex).

Claude Code's update command replaces the plugin only when its version number changes. To get newer changes from `main` under the same version number, run `claude plugin marketplace update dark-factory` first, then `claude plugin uninstall factory@dark-factory --scope user`, then the `claude plugin install` command again.

**Switching from a local folder:** first remove the old registration with `claude plugin marketplace remove dark-factory` (this also uninstalls the plugin) or `codex plugin marketplace remove dark-factory`, then run the install commands.

**Local clone or extracted release ZIP:** you can instead run the install commands from that folder with `"$PWD"` in place of the URL. Use the ZIP for your client (`-claude-code.zip` or `-codex.zip`). Update the folder first (`git pull`, or replace its contents with the newer ZIP's), then run the update commands. For Codex, run only `codex plugin add factory@dark-factory`.

## What Factory writes

| Default location | Contents |
| --- | --- |
| `codekb/` in the application (`docs/`, `graphs/`, `issues/`, `knowledge/`, `domain/`) | CodeKB documents and approved graph, Issue and knowledge metadata, staged but never committed or pushed |
| `codekb/state/.git/` in the main worktree | Run history and reports (`runs/<RUN_ID>/`), approvals and other private records, outside Git |
| `codekb/drafts/` in the main worktree | CodeKB drafts, outside Git |
| `~/.local/state/dark-factory/snapshots` (Linux), `~/Library/Application Support/dark-factory/snapshots` (macOS) | Preview copies of the code |
| `~/.config/dark-factory/runtime-auth.key` | Key that protects preview records |

Review the committed part of `codekb/` before you commit it, because anyone who can read the repository can then read it. Committed metadata is for reference and never authorizes a run. To search it:

```sh
python3 plugins/factory/bin/factory assets show --repo /path/to/application --term src
```

If a repository still has the storage of 0.17.0 or earlier (`.dark-factory/` and `dark-factory/` in the Git directory), run `factory storage migrate --repo /path/to/application` once. `git clean -fdx` deletes the private records. See [compatibility](compatibility.md#保存先の統合0171).

## Where the code is

| Path | Contents |
| --- | --- |
| [`plugins/factory/factory/`](../plugins/factory/factory) | The Python package that does the work |
| [`plugins/factory/bin/factory`](../plugins/factory/bin/factory) | Command-line entry point |
| [`plugins/factory/skills/`](../plugins/factory/skills) | Skills for Claude Code and Codex |
| [`scripts/`](../scripts) | Helper tools, such as the doctor, the recipe check and the packager |
| [`tests/`](../tests) | Tests |
| [`formal/`](../formal) | Lean models and proofs |
| [`examples/`](../examples) | Example recipes |
| [`docs/`](../docs) | Guides |

To start reading the code, pick a file in `plugins/factory/factory/`.

| You want to know about | File |
| --- | --- |
| Commands and options | [`cli.py`](../plugins/factory/factory/cli.py) |
| How stages and gates advance | [`workflow.py`](../plugins/factory/factory/workflow.py) |
| How run state is saved | [`state.py`](../plugins/factory/factory/state.py) |
| Model calls | [`agents.py`](../plugins/factory/factory/agents.py) |
| Reading sources and the graph | [`sources.py`](../plugins/factory/factory/sources.py), [`knowledge.py`](../plugins/factory/factory/knowledge.py) |
| Change risk | [`risk.py`](../plugins/factory/factory/risk.py) |
| Creating the review branch | [`branch.py`](../plugins/factory/factory/branch.py) |
| Docker previews | [`preview.py`](../plugins/factory/factory/preview.py) |
