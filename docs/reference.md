# Reference

English • [日本語](reference-ja.md)

Commands, stop codes, the doctor and the recipe check, files to list in `regression_paths`, plugin notes, the places Factory writes to and where the code is. For everyday use, see the [README](../README.md).

## Commands

`python3 plugins/factory/launcher/factory <command> --help` shows the options. `start`, `stage`, `issue` and `queue add` repair a `BLOCK` of `requirements`, `spec` and `implement` by default, with up to three attempts per stage, each making separate worker and reviewer requests to the model, plus one [premise check](runtime-controls.md#premise-check) request before a third attempt that follows a review `BLOCK`; `--no-auto-repair` turns off the automatic repair only, not the premise check ([automatic repair](runtime-controls.md#automatic-repair)).

| Command | What it does |
| --- | --- |
| `workflow` | Show the stage and gate definitions |
| `start` | Create or resume a run and go to the stage you name |
| `scaffold` | List, and after a person confirms create, the starter files of a repository without code ([steps](../README.md#start-from-an-empty-project)) |
| `stage` | Run one stage |
| `issue` / `issue-release` | Bind an Issue to a run / release an Issue hold |
| `status` | Show a run's state |
| `clarify` | Show and answer a requirements question |
| `approval` / `expectations` | Operator approval / fix expected results before implementation |
| `requirement-evidence` | Read the candidate requirements of a blocked attempt |
| `review-notes` | Read why attempts of any stage were blocked, which Factory version ran them, what changed next, and review advisories |
| `serve` | Open a verified preview |
| `graph` | Query, export and publish the source graph |
| `codekb` | Draft, show, save, check freshness and check candidates |
| `domain` | Manage domain knowledge and propose Issue splits |
| `queue` | Process several Issues in order |
| `assets` | Read and publish committed metadata |
| `storage` | Migrate from the old storage layout |
| `interventions` / `retrospective` / `improvement` | Record human operations, look back, track improvements |
| `delivery` | Delivery receipts, and `pr-create` to publish a passed run as a pull request ([conditions](delivery.md#publish-a-passed-run-as-a-pull-request)), and `pr-status` to read its checks and reviews ([verdicts](delivery.md#follow-up-the-pull-request)) |
| `self-host` | Inspect the self-host runner |

`start`, `stage` and `queue add` accept `--workspace` when they create a run. The `implement` worker of that run may ask for more files of the pinned commit and for the places where a literal string occurs, and what it receives is also sent to the model ([reading more files](runtime-controls.md#reading-more-files)). With a recipe, Factory also runs its `static` checks on the proposal, of any change-risk band, before review, in a local container without network, and sends parts of the output of failed checks to that worker ([static checks before review](runtime-controls.md#static-checks-before-review)); this needs Docker and the recipe's image. It is off by default, is fixed for the life of the run, and cannot be added to a saved run or used with a self-host grant.

`start`, `stage` and `queue add` also accept `--review-advisories` when they create a run. The `requirements`, `spec` and `implement` reviewers of that run list findings that do not block apart, and `review-notes` shows them ([review advisories](runtime-controls.md#review-advisories)). It is off by default, is fixed for the life of the run, and cannot be added to a saved run or used with a self-host grant.

## Error and stop codes

These are the main codes. A command error appears in `reason_code` or `error`; a stopped run shows `stop_gate.reason` in `status`. When the output has a `next_action`, follow it.

| Code | Meaning and action |
| --- | --- |
| `storage_migration_required` | Storage from 0.17.0 or earlier is present. Run `factory storage migrate --repo <app>` |
| `snapshot_capacity_exceeded` | More than 2,000 tracked files or 16 MiB. Reduce them and start a new run ([when it is checked](#size-check-of-the-commit), [#164](https://github.com/yoshidashingo/factory/issues/164)) |
| `sensitive_path` | The name or content of a committed file matches the credential check. For a file whose content matched, `sensitive_locations` in the command's error gives the line and column of the first match, never the matched text ([what to do](runtime-controls.md#files-that-stop-source-analysis)) |
| `initial_commit_required` | The repository has no commit. Create the first one |
| `unborn_branch` | Other branches or the history have commits, but the current branch has none. Switch to a branch that does, or create its first commit |
| `asset_publication_failed` | There are three main causes: `codekb/graphs/graph.json` was unstaged and left there, it was edited by hand, or `codekb/` is in `.gitignore`. If it is in `.gitignore`, remove it from there first. To keep the content as Factory made it, run `git add codekb/graphs` and commit. To discard it, run `git add codekb/graphs && git restore --staged --worktree codekb/graphs`, which returns it to the last commit. Then rerun the stage |
| `unsupported_platform` | Not macOS, Linux or WSL |
| `agent_runtime_unavailable` | The model CLI cannot be used. Check its version, sign-in and connection ([#155](https://github.com/yoshidashingo/factory/issues/155)) |
| `repository_test_required` | The repository declares a test command and the recipe neither runs nor waives it. See [repository tests](runtime-controls.md#repository-tests-and-sandbox-limits) |
| `repository_test_baseline_failed` / `repository_test_unavailable` | The tests already fail on the unchanged base / could not be run |
| `recipe_required` / `recipe_invalid` | The recipe is missing or refused. Read `recipe_error` and fix it. A new `start` reports `reason_code` `run_not_created` with `next_action` `correct_recipe_then_retry_start` |
| `issue_scope_incomplete` | The files declared by the Issue could not all be supplied. Fix the declaration or split the Issue |
| `review_blocked` / `spec_review_blocked` | A review failed. Fix the cause, then [rerun the stage](../README.md#rerun-a-stage-after-a-block) |
| `clarification_required` | Answer the question |
| `operator_approval_required` / `change_risk_approval_required` | A person's approval is needed |
| `change_risk_coverage_unresolved` | The impact could not be analyzed. Approval cannot waive it; fix the cause and start a new run |
| `stage_running` / `stage_lease_expired` | A stage is running, or its process stopped. Confirm it has ended, then rerun |
| `repository_has_code` / `plan_changed` | `scaffold` works only without code. `plan_changed`: the repository changed during the confirmation, so run it again |
| `human_confirmation_required` | A person must run `scaffold --apply`, `codekb save`, `domain apply`, `interventions` or `improvement` in an interactive terminal. `delivery pr-create` and `--create-pr` report it as `reason_code`. `approval`, `expectations`, `clarify answer`, `issue-release` and `queue abandon` report `error` `operation_failed` with `error_type` `HumanConfirmationError` |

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

## How to read `stages.implement.diagnostic`

For two of the reasons that stop `implement`, `stages.implement.diagnostic` in `status` shows the cause. It covers only the latest attempt. It does not appear for other reasons, or when the reviewer did not name a criterion by its ID.

| `kind` | When it appears | How to read it |
| --- | --- | --- |
| `requirement_mismatch` | The reviewer judged that the proposed edits do not meet the approved acceptance criteria | `targets` gives the ID of each unmet criterion and of its requirement. `position` is its place in `acceptance_mapping.requirements`, counted from 1. `failed_checks` lists the IDs of failed checks. When it is empty, only the reviewer blocked the edits |
| `edit_rejected` | A check refused the proposed edits before they were applied to the files, and `stop_gate.failure_class` is `edit_rejected`. It does not appear when the refusal was for a path that Factory cannot change, such as `.github/` or `CLAUDE.md` (`control_path`), a credential path such as `.env` (`sensitive_path`), or content that matches a credential format (`unknown` or `sensitive_path`) | `check` names the rule. For `duplicate_full_path` with `positions` of `[1, 3]`, the first and third edits both replace or delete the same whole file |

It never shows the content or paths of the proposed edits. See [retry reviews](runtime-controls.md#retry-reviews).

After a review `BLOCK` of `implement`, the next worker is told to start from the rejected candidate and keep the parts the findings do not implicate, only when the review saved findings and at least one candidate file is shown to the worker. Files that are only named (too large, credential-like or not supplied) are to be written again from the pinned files. From the second review `BLOCK` on, the worker is instead told to question the approach.

## Doctor and recipe check tools

`factory_doctor.py` (the doctor) and `factory_recipe_check.py` (the recipe check) are in these places.

| How you got Factory | Where the two tools are |
| --- | --- |
| Cloned the repository | `scripts/` |
| Extracted a release ZIP of 0.17.4 or later (for Codex, Claude Code or OpenCode) | `scripts/` in the extracted folder. After installation, the copies in `plugins/factory/scripts/` also work |
| Registered the GitHub repository and installed the plugin | Not included. Use `scripts/` in a clone of the repository |

The release ZIPs do not contain the other tools in `scripts/`, or `examples/`. See [operator tools](operator-tools.md) (in Japanese) for how to use them.

The recipe check reports `accepted` as `true` when the recipe passes and `false` when it does not, with these values in `errors`. It measures the commit only when there is no other error. With `recipe_too_large` or `invalid_recipe_json`, it also reports `missing_required_categories`. Fix the file size or the JSON syntax first.

| Value | Meaning and action |
| --- | --- |
| `invalid_path_or_recipe_location` | The path of the application or of the recipe is wrong, the application repository has no commit, or the recipe is inside the application repository or is a symbolic link |
| `recipe_unreadable` / `recipe_too_large` | The recipe cannot be read / is larger than 64 KiB |
| `invalid_recipe_json` | The JSON syntax is wrong, or a key appears twice |
| `missing_required_categories` | There is no check of a category named in `missing_categories` (`static`, `acceptance` or `red_team`) |
| `duplicate_check_ids` | Two or more checks have the same ID |
| `invalid_recipe` | A field has a wrong value. Fix the field named in `recipe_error` |
| `snapshot_capacity_exceeded` | The current commit has more than 2,000 files or 16 MiB in total. Reduce the tracked files and commit |
| `snapshot_capacity_unavailable` | A symbolic link or submodule is committed, or Git could not be read |

### Size check of the commit

When you give a recipe, these commands check the number of files and the total size of the target commit before any model call.

| Command | When it checks | Which commit it checks |
| --- | --- | --- |
| `factory start` | When you give a recipe | The starting commit of a new run. With `--run`, the commit saved in the run |
| `factory issue` | When you give a recipe and `--through` names `preview` or a later stage. `--through spec` does not check | The commit saved in the run |

`factory_recipe_check.py` looks at the current commit (`HEAD`). Before you use it for a run you want to resume, confirm that `revision` in its output is the commit of the run. The number of files and the size after the proposed edits are checked again at `preview` ([details](runtime-controls.md#preview-snapshot-capacity)).

## Files to list in `regression_paths`

Except for a change rated `low`, list every file that the change affects in `regression_paths` of the `acceptance` checks. If one is missing, the run stops before preview. The CLI error does not name the missing file. Look at `change_risk.affected_paths` in `status`. It shows at most 32 paths. With 33 to 256 affected files, `affected_paths_omitted` gives the number of the rest. With 257 or more, that number is too small. Listing a file that is not affected does not stop the run.

| State of the repository and the change | Files to list |
| --- | --- |
| Every file is Python or a document, and no code calls the functions below | The files to change, and the files that use them directly or through other files |
| At least one file is not Python, a document, or a data or configuration file (`.json`, `.toml`, `.yaml`, `.gitignore` and so on), or the change adds or edits a file that is neither Python nor a document | Every file except documents |
| Python code calls `eval`, `exec`, `importlib.import_module` or a similar function (even if the call does not load a module; [what is detected](change-risk.md#動的importの検出範囲), in Japanese) | Every file except documents |

**Media files** (the ones that pass under "Files the model does not read" below) do not need to be listed.

A **document** is a file whose name ends in `.md`, `.markdown`, `.rst`, `.adoc` or `.txt`, except a `.txt` file whose name starts with `requirements` and `CMakeLists.txt`. `LICENSE`, `package.json` and `.gitignore` are not documents.

**Some files are not accepted.** If a file that the table above requires is committed but is not accepted, a code change stops before preview.

- A file whose path contains `*`, `?`, `[` or `]`. This includes files in a folder such as `[slug]` in Next.js.
- `.env.example`, `.env.sample` and `.env.template`. Leave these out of the commit.

**The limits** are 64 paths in one check and 512 in a recipe. Put the paths beyond 64 in another `acceptance` check.

### Files that stop the run even when the list is complete

If one of these is committed, a code change does not reach preview even when `regression_paths` is right.

| File | What happens |
| --- | --- |
| A symbolic link (such as `CLAUDE.md` pointing to `AGENTS.md`) or a submodule | A run with a recipe stops with `BranchError`. The recipe check reports `snapshot_capacity_unavailable` |
| A file other than a document or a media file that is binary (such as `.so`, `.zip` or `.sqlite`), not UTF-8 (such as a Shift_JIS CSV) or larger than 1 MiB (such as a large `package-lock.json`) | The change is rated `unknown` |
| A Python file that cannot be analyzed (for example, it has a syntax error, starts with a BOM, or uses a relative import of a missing module) | The change is rated `unknown` |
| 65 or more files over 4,000 characters, not counting documents | The change is rated `unknown` |

Approval cannot move `unknown` forward. `change_risk.omissions` in `status` gives the reason, the count and the file names (up to 12 for each reason).

### Files the model does not read (images, fonts, PDF and so on)

The contents of images, fonts, PDF, audio and video files are not sent to a model. Committing them does not stop a change to other files. `stages.analyze.unread_media` in `status` gives their count and names (up to 12).

- **Suffixes**: `.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.avif`, `.ico`, `.bmp`, `.tif`, `.tiff`, `.woff`, `.woff2`, `.ttf`, `.otf`, `.pdf`, `.mp3`, `.mp4`, `.webm`, `.ogg`, `.wav`
- **Content check**: a file whose first bytes do not match its suffix, or that has a ZIP structure at its end, is not one of them. A file with no NUL is not one of them either. If it reads as UTF-8 (such as a text-only PDF or an `.svg`), it is treated as text: **its contents are sent to the model**, and it counts among the files to list (larger than 1 MiB, the change is rated `unknown`). If it does not, the change is rated `unknown`. A file built to be both an image and code is not detected for languages other than Python.
- **Size**: at most 16 MiB of files with these suffixes are read. Files beyond that count as larger than 1 MiB or binary.
- **Replacing and deleting**: if the change rewrites or deletes one of them, it is rated `unknown`, because the model has not seen it.
- **Issue declarations**: if the issue names a folder that holds them as a change target, `requirements` stops with `issue_scope_incomplete`. Narrow the declaration to the files or folders that hold code.

## More on installing and updating the plugin

The install and update commands are in the [README](../README.md#use-it-from-claude-code-or-codex).

Claude Code's update command replaces the plugin only when its version number changes. To get newer changes from `main` under the same version number, run `claude plugin marketplace update factory` first, then `claude plugin uninstall factory@factory --scope user`, then the `claude plugin install` command again.

**Switching from a local folder:** first remove the old registration with `claude plugin marketplace remove factory` (this also uninstalls the plugin) or `codex plugin marketplace remove factory` (a registration made by 0.17.x or earlier is named `dark-factory`), then run the install commands.

**Local clone or extracted release ZIP:** you can instead run the install commands from that folder with `"$PWD"` in place of the URL. Use the ZIP for your client (`-claude-code.zip` or `-codex.zip`). The OpenCode ZIP (`-opencode.zip`) is installed differently ([README](../README.md#opencode)). Update the folder first (`git pull`, or replace its contents with the newer ZIP's), then run the update commands. For Codex, run only `codex plugin add factory@factory`.

**Going back to an older version:** 0.17.2 and earlier cannot read a run in which 0.17.4 refused the proposed edits and recorded `failure_class` `edit_rejected`. Finish that run with 0.17.4 ([notes on updating](compatibility.md#更新するときの注意), in Japanese).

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
python3 plugins/factory/launcher/factory assets show --repo /path/to/application --term src
```

If a repository still has the storage of 0.17.0 or earlier (`.dark-factory/` and `dark-factory/` in the Git directory), run `factory storage migrate --repo /path/to/application` once. `git clean -fdx` deletes the private records. See [compatibility](compatibility.md#保存先の統合0171).

## Where the code is

| Path | Contents |
| --- | --- |
| [`plugins/factory/factory/`](../plugins/factory/factory) | The Python package that does the work |
| [`plugins/factory/launcher/factory`](../plugins/factory/launcher/factory) | Command-line entry point |
| [`plugins/factory/skills/`](../plugins/factory/skills) | Skills for Claude Code and Codex, also used to generate the OpenCode skills |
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
