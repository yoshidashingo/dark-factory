# Runtime controls

Runtime controls keep each model attempt bounded and make local preview use explicit.

## Preview snapshot capacity

With a recipe, `factory start` checks the pinned Git revision before any model call. `factory issue --through preview` (or a later stage) checks the saved run revision before binding the issue or starting workflow stages. Binding an issue without `--through`, or resuming only through an earlier stage, does not perform this preview preflight. A snapshot may contain at most 2,000 files and 16 MiB (16,777,216 bytes) in total. Git tree sizes are counted per path, including paths that share the same blob. Untracked and working-tree changes do not affect this check. When resuming with `--run`, Factory checks the run's saved revision even if HEAD has moved.

If either limit is exceeded at start, the command reports `snapshot_capacity_exceeded` and `snapshot_capacity` with `total_bytes`, `limit_bytes`, `total_files`, and `limit_files`. The refusal is saved under `status.snapshot_preflight`.

For an existing run, direct `factory stage preview` checks the saved base's file count before validating edits. The base may exceed the byte limit if the candidate reduces it. The resulting candidate must satisfy both limits before export or container startup. A candidate refusal is recorded in `status.stages.preview.history` with the same classification and totals.

The 1 MiB edit-blob limit applies separately to each proposed edit. It does not replace the total snapshot limits. Factory does not raise the limits or omit files to make a snapshot fit. Doing so would change the reviewed snapshot or its resource bounds. Reduce the tracked content or proposed edits as appropriate, commit the intended base changes, and start a fresh run. Capacity checks do not waive path, file-type, or secret checks.

## Recipe authorization

`verify` and `serve` require the operator-authored recipe again. The command normalizes it and compares it with the recipe bound to the approved specification and preview. Before starting Docker, Factory verifies a keyed MAC over the run, repository, base revision, candidate commit, preview attempt, artifact, recipe, snapshot, and image identities.

```text
factory stage verify --repo . --run <RUN_ID> --recipe /absolute/path/recipe.json --allow-model-data
factory serve --repo . --run <RUN_ID> --recipe /absolute/path/recipe.json --ttl-seconds 3600
factory status --repo . --run <RUN_ID> --recipe /absolute/path/recipe.json
```

The key is created on the first approved preview, or by [`--create-pr`](delivery.md#choose-publication-when-the-run-starts) before that, outside the repository and Git state: `~/.config/dark-factory/runtime-auth.key` on macOS, or the XDG configuration directory on Linux. Windows is not supported for preview and verify, because Factory cannot check there that only the operator can read the key. The key directory and file are private. Status reads the key without creating or changing it. A missing key, changed artifact, or recipe mismatch stops execution before Docker starts. Rebuild a preview in a fresh run when an old run has no valid authorization.

When a recipe is refused on loading, the error has `recipe_error`, for example `checks[1].argv[3] must not contain control characters.` Positions start at 0. The text names only fields, positions, and limits, never a value from the recipe. `start` still reports `run_not_created` with `next_action: correct_recipe_then_retry_start`; other commands, and `start --run`, report `reason_code: recipe_invalid`.

## Files that stop source analysis

`analyze` stops before any model call when a committed file looks like it holds a credential. The failure class is `sensitive_path`. The error of `start` and `stage analyze` lists the files under `sensitive_files`, each with one reason:

- `sensitive_name`: the file or directory name is a typical credential name, such as `.env` or `*.pem`. The content was not checked.
- `obvious_secret_content`: the content matches a known credential form.

A name is a credential name when it is on a fixed list, such as `.env`, `*.pem` or a file under `secrets/`, or when it contains `secret`, `credential`, `token`, `password` or `passwd` as a word of its own (`api_token.json`). For program source and stylesheets (`.ts`, `.tsx`, `.js`, `.jsx`, `.mjs`, `.cjs`, `.py`, `.pyi`, `.go`, `.rs`, `.java`, `.kt`, `.swift`, `.rb`, `.php`, `.c`, `.h`, `.cc`, `.cpp`, `.hpp`, `.cs`, `.scala`, `.css`, `.scss`), `token`, `password` and `passwd` do not count, so that `token.ts` or `reset-password.tsx` can be analyzed; `secret` and `credential` still do. The content of such a file is checked more strictly than that of other files. A quoted value of 8 or more characters without spaces counts as `obvious_secret_content` when it is assigned to a name that contains `token`, `password`, `passwd`, `secret` or `api_key` (also `apiToken`, with a type annotation, or with `:=`), when it is the fallback after `||`, `??` or `or` in such an assignment, or when `#define` gives it to such a name. Values with `${…}`, values with non-ASCII characters, lowercase words joined by `_`, `-`, `/` or `.` (`access_token`, `/oauth/token`) and the usual placeholders do not count for this stricter check. It can still stop a file on a harmless constant such as `"accessToken"`. It is not exhaustive. It misses, for example, a value passed as an argument (including a default of `getenv`), a value that contains spaces or quotes, a value in an array, a comparison with `===`, an assignment with `||=`, triple-quoted and verbatim strings, and a passphrase of lowercase words assigned to a compound name such as `apiToken`. Such a value is then sent to the model.

Open each listed file before you change anything. Read the committed version with `git -C <PATH> show <REVISION>:<FILE>`, where `<PATH>` is the repository that you gave to `--repo`, `<FILE>` is the path as listed, and `<REVISION>` is `revision` in the output of `factory status`. The check reads that version, and your working copy may differ.

- **It holds, or may hold, a real credential.** Remove the file or the value from Git (for a whole file, `git rm --cached <FILE>` and an entry in `.gitignore`), and keep the value outside the repository. Replace the credential at its issuer, because Git history keeps the old value. Never rename the file or split the value to get past this check: the check knows only a few forms, so a renamed file with an ordinary `DB_PASSWORD=...` line passes and its value can be sent to the model.
- **You opened a `sensitive_name` file and confirmed that it holds no credential.** You may rename it. Its content can then be sent to the model.
- **The value in an `obvious_secret_content` file is synthetic**, for example in a test. Split it so that the file does not contain it whole. The rest of the file can then be sent to the model.

Commit the change and start a new run, because a run stays on its original commit.

The error shows at most 20 files and the last 200 characters of a long path; `sensitive_files_not_shown` counts the rest. It never shows the matched text or the contents of the line. Control, invisible, and blank characters in names appear as escapes. A path is withheld when it contains a known token form, anywhere in the name, or an assignment such as `password=...`; other secrets in a name cannot be recognized and are shown. To find a withheld file, list the tracked names yourself with `git ls-files`.

For a visible `obvious_secret_content` file, `sensitive_locations` identifies the first match in the committed file. `file_index` counts from 0 in `sensitive_files`. Both `line` and `column` count from 1. LF and CRLF each end one line. Columns count Unicode code points, including a tab as one character. The category is `private_key_header`, `recognizable_token`, or `quoted_credential`. For an assignment spanning several lines the position points to the key, including its opening quote if present. Check the whole file for other matches. Name-only omissions and withheld paths have no location.

The lists go to stderr of that command. Factory does not save them in the run or send them to a model, so `status` shows only the failure class. A coding agent that runs Factory for you reads stderr, so it does see the listed paths. To see the list again, rerun `factory stage analyze --repo <PATH> --run <RUN_ID> --allow-model-data`, which uses one of the three attempts, or start a new run. The check covers known forms only and is not a complete secret scan.

## Platforms

Run the stages on macOS or Linux, including WSL. Saving a graph, an issue record, or domain knowledge to the repository needs directory handles and locks that native Windows does not offer. On native Windows, `graph` and later stages, issue triage, and `domain apply` stop with `error: unsupported_platform` before they call a model, start a container, or ask a person to confirm. Read-only commands such as `assets show` and `domain show` are not blocked, but no part of Factory has been verified on a native Windows computer.

JSON output is always UTF-8, also when redirected on a system with another code page.

## Agent runtime

Model-backed stages run through one CLI, chosen by the operator:

```text
factory start --repo . --allow-model-data --agent-runtime claude-code
```

| `--agent-runtime` | CLI | Requested model and effort |
| --- | --- | --- |
| `codex` (default) | Codex CLI 0.162.1 | Codex CLI's default model (`codex-default` in records), `high` |
| `claude-code` | Claude Code 2.1.351 or a later 2.x release | `claude-opus-5-5`, `high` |

`start`, `stage`, `issue`, `queue run`, and `scripts/factory_issue_triage.py triage` accept the option. Without it, Factory reads `FACTORY_AGENT_RUNTIME`; only when that is empty does it read the older `DARK_FACTORY_AGENT_RUNTIME`; otherwise it uses `codex`. `FACTORY_AUTH_DIR` (older name: `DARK_FACTORY_AUTH_DIR`) moves the preview key folder. Releases before 0.18.0 read only the older names. Factory never switches to the other runtime after a failure. Pass the option (or set the variable) for every command of a run. If a run has already used Claude Code and neither is given, Factory stops instead of sending its data to Codex; `queue run` holds such an entry with the reason `agent_runtime_choice_required`. This check reads the saved call records, so it cannot see a call that is still running, a call that was interrupted or killed, or a call made by `factory_issue_triage.py triage`. Pass the option yourself in those cases.

Claude Code calls request the effort `high`. Set `FACTORY_CLAUDE_EFFORT` to `low`, `medium`, `high`, `xhigh` or `max` to change it for every worker and reviewer call of a command; any other value stops the command before a model call. Give it again on each command, because the run does not save it. Each call record shows the effort that was requested. Releases up to 0.18.8, and other builds without this variable, refuse to load a run that contains a Claude Code record with an effort other than `max` (`Runtime history is invalid`), which includes every run made with the default: finish such a run with a build that has it.

Codex calls pass no model. The pinned CLI picks its own default for the signed-in account, which can change without a Factory release, and Factory ignores the model set in your Codex configuration. Codex does not report the model that answered, so the run does not show which one it was. Releases up to 0.17.2 requested `gpt-6-luna`. Their saved call records stay readable, but those releases cannot read a run that contains a `codex-default` call, so finish such a run with a version that records it.

Codex calls request the effort `high`. Set `FACTORY_CODEX_EFFORT` to `low`, `medium`, `high`, `xhigh` or `max` to change it for every Codex worker and reviewer call of a command; unset or empty means `high`, and any other value stops a command given with `--allow-model-data` before a model call or a queue claim. Commands without it, and Claude Code calls, ignore the variable. Give it again on each command, because the run does not save it. A CodeKB draft started with another effort is not resumed. Each call record shows the effort that was requested. Builds without this variable, including releases up to 0.18.6, requested `max` and refuse to read a run that contains a Codex record with another effort, so they cannot read a run made with the default `high`: finish such a run with a build that has the variable. To avoid this obstacle, set `FACTORY_CODEX_EFFORT=max` on every command of the run, from the first one; it does not repair a run that already has another effort, and it does not remove other incompatibilities (releases up to 0.17.2 cannot read `codex-default` records). Runs and records made with `max` stay readable, and resuming one without the variable makes its later calls at `high`.

Factory 0.14.13 and earlier accept only Codex call records and refuse to read a run that used Claude Code. Finish such a run with a version that has this option.

With `claude-code`, each worker and reviewer call is a separate `claude -p` process in an empty temporary directory. Before sending data, Factory checks the version and the required options without signing in. The call offers no tools, MCP servers, or skills, ignores user, project, and local settings, and does not save the session. Settings and hooks managed by an organization still apply, and Factory cannot prevent or detect them before the call. Do not use this runtime where a managed hook runs: the hook can receive the request, and the response is rejected afterwards. Factory also rejects the response if the session reported any other tool, a subagent, or an answer from another model, or if the answer does not match the response schema. Later 2.x releases are accepted because Claude Code updates often; these checks run on every call.

Sign in with `claude` first, or set `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN`. When an API key is set, Claude Code may bill it instead of a subscription. Endpoint, proxy, Amazon Bedrock, and Google Vertex AI settings are not passed on, so those setups are not supported. The response schema is passed as a process argument, so other processes of the same computer can read it while the call runs; stage data goes through standard input.

## Repository tests and sandbox limits

A run that is already in progress keeps its recipe. If that recipe has no `repository_test` and the repository declares a test command, the run stops and must be created again with an updated recipe.

When the pinned `package.json` has a `scripts.test` (other than the `npm init` placeholder), or cannot be parsed, a run with a recipe stops before any model call, up to and including `implement`, unless the recipe has `repository_test`:

```json
"repository_test": {"check_id": "repository-test"}
```

or, to run no repository test and record why:

```json
"repository_test": {"waive_reason": "The suite needs a network service that the sandbox does not have."}
```

The designated check is one of `checks`. Its `argv` must be `npm test` (or `npm run test`, `node --run test`, `pnpm test`, `yarn test`), or a `sh -c` or `bash -c` script that ends with one of them, for preparation such as copying the read-only tree to `/tmp`. This guards against running part of the tests by accident; it does not prove what the script does before. Its `timeout_seconds` may be up to 1800. Only `package.json` is detected; a recipe for another kind of repository can still designate a check, under the same `argv` rule only when a test script is declared. A script of the shell form is also refused when it has `||`, `<<`, a line continuation, `exit`, `exec` (other than before the final command), `return`, `trap`, `alias` or a function definition before that command.

A worker that was shown test output can repeat it, so its summary is not saved; a fixed sentence takes its place.

The retry's implement worker and reviewer also receive, within the usual source limits and guards, up to 5 pinned test files that the failure output names and the existing files the failed candidate edited (not in a self-host scoped run, whose files are fixed by its grant). The worker is also given that candidate.

On the candidate, Factory fails the test without running it when the candidate changes the `test`, `pretest` or `posttest` script of the root `package.json`, or a script they call by name; changes the root `.npmrc`; or deletes or renames a file that looks like a test (in `test/`, `tests/`, `__tests__/` or `spec/`, or named like `*.test.js`, `*.spec.ts`, `test_*.py` or `*_test.py`). A run in which any `node --test` summary reports 0 tests also fails, on the base too. The reason reaches the repair worker. To make such a change on purpose, waive the test in the recipe. Edited test files and the reported test count are shown to the reviewer.

This does not guarantee that the tests still test anything. A candidate can empty or skip tests inside a file, end the process from the code under test, or change a test runner's configuration, a nested `package.json`, or files a script reads. A 0-test result of another runner is not detected. Those are left to the review.

A recipe may raise the limits of every container that runs candidate code. Omitted keys keep the default, and values below the default are refused:

```json
"sandbox": {"memory_mb": 4096, "cpus": 4, "pids": 1024, "tmpfs_mb": 1024}
```

| Key | Default | Maximum |
| --- | --- | --- |
| `memory_mb` | 512 | 8192 |
| `cpus` | 1 | 8 |
| `pids` | 64 | 4096 |
| `tmpfs_mb` | 64 | 4096 |

`implement` runs the designated check like this:

- Before the first worker call, on the unchanged base. A pass is remembered for the run, image and recipe. If it fails, the command stops with `repository_test_baseline_failed` and uses no attempt.
- After the worker's edits pass the host checks, on the base with those edits, **before the independent review**. Candidate code is therefore executed before anyone has reviewed it, **also for `high` and `unknown` risk and before the rollback approval**, which those risks need only before `preview`. This is so with and without `--workspace` (whose static checks also run on every risk band). The end of a failed test's output is saved in the run's private database. To keep candidate code from running before review, waive the test in the recipe.
- The container runs only the check: the application server is not started, and the network, file system, user, capability and mount restrictions are those of `preview`.

If the check fails on the candidate, no reviewer call is made and the attempt ends as `failed` with `repository_test_failed`. It counts toward the three attempts, and automatic repair continues. The next implementation worker receives the check ID, the exit status and the end of the output (at most the last 8,192 bytes of stdout and of stderr, control characters removed, lines that look like credentials withheld, and a first line cut off by that limit dropped) as untrusted data. This filter is best effort, so do not let tests print real credentials. The [premise check](#premise-check) before a third attempt, a separate session of the same runtime, receives the same data, including this output. The reviewer does not. An older release without this feature refuses to load a run with a `repository_test_failed` or `repository_test_unavailable` attempt (`Invalid failure classification`), so finish such a run with a build that has it. That text is produced by unreviewed code and goes to the model of the selected runtime under the consent of `--allow-model-data`. It is saved in the run's private database and is not shown in `status` or reports. This is the one case in which raw check output reaches a worker.

If Docker or the image is unavailable, nothing passes: before an attempt the command stops with `repository_test_unavailable`, and during one the attempt fails with that class. `preview` and `verify` run the designated check again with the other checks, as before, with the application running.

## Timeouts, attempts, and progress

Each agent call has a 1800 second timeout by default. Operators may set a timeout for a specific stage and role from 30 to 7200 seconds:

```text
factory stage implement --repo . --run <RUN_ID> --agent-timeout implement:worker=300 --allow-model-data
```

`queue run` takes the same option. It applies to every entry of that batch and is not saved with the entries, so give it again when you continue a held run by hand. `codekb draft` takes one number for all its model calls, for example `--agent-timeout 7200`. Issue triage always uses 1800 seconds.

A longer limit also means a longer wait when a model CLI does not answer: with 7200 seconds, three attempts of one call can take six hours.

The `v0.15.0` release and earlier accept at most 1800 seconds and refuse to read a run that contains a call with a longer limit. A later build can also report version `0.15.0`, so compare the source commit, not only the version. Finish such a run with a build that accepts 7200 seconds. The older build does not change the saved run.

Timeout overrides do not change the model-data consent requirement. One stage has a persisted budget of three attempts shared across retries and resumes. An automatic retry requires a private receipt produced by the same `Store` call that committed the failed `model_timeout`. Before allocating the next attempt, the store uses `BEGIN IMMEDIATE` to re-read the durable history and confirm that the expected attempt is still the latest failed timeout and that the three-attempt budget remains. A missing or stale receipt, a concurrent finalization, a `BLOCK` as the latest attempt, or another failure class stops with `StateError` without allocating an automatic attempt. The one other source of automatic attempts is [automatic repair](#automatic-repair). This prevents an intervening completion or failure from turning an old timeout into retry authorization.

While a model call runs, Factory renews the stage lease every 30 seconds. A transient renewal failure is retried at the next interval, and the number of failures is saved with the next successful renewal or at the end of the attempt; `status` shows it as `lease_renewal_failures`. Factory versions without this field refuse to read a run that contains it, so finish or restart such a run before going back to an older version. If the saved lease names another owner, renewal stops, a model call or preview Docker command in progress is stopped with its child processes, the remaining preview checks are skipped, and the attempt cannot start its review or save its result. The lost attempt ends with `StageOwnershipLostError`; it does not write to the history, which belongs to the new owner. The loss is noticed at the next renewal, so a command can still start in the meantime. The preview container of the lost attempt is still stopped and removed. The run lock, not lease expiry, prevents two processes from executing the same stage. When a lease passes its expiry, `status` reports `stage_lease_expired` without changing the run: confirm that the recorded process has stopped, then rerun the stage. The interrupted attempt still counts toward the budget.

### When Factory stops a child process

| Event | Model CLI | Preview Docker command | What is saved |
| --- | --- | --- | --- |
| The call reaches its time limit | Stopped with its child processes | Stopped with its process group; the container is replaced or removed | The attempt fails; an automatic retry follows only within the three-attempt budget |
| The saved lease names another owner | Stopped at the next renewal, so within about 30 seconds | The same, and the container is removed | Nothing; the history belongs to the new owner |
| Renewal fails for another reason, such as a busy database | Continues | Continues | `lease_renewal_failures` |
| Ctrl-C, or a default `SIGTERM` or `SIGHUP` to Factory | Stopped with its child processes | Stopped, and the container is removed | The attempt is `interrupted` and counts toward the budget |
| `SIGKILL` of Factory, or a power loss | Not stopped | Not stopped | The attempt stays `running`; the next run of the stage records it as `interrupted` |

A resumed stage continues the same attempt count and keeps the recorded approvals. An approval that was still missing before the interruption is still required. The two paragraphs below give the limits of this policy.

On a timeout, an oversized response, Ctrl-C, or a default `SIGTERM`/`SIGHUP` to Factory, macOS and Linux stop the model CLI together with its child processes. A child that starts its own session is outside this control. A forced `SIGKILL` of Factory cannot run any cleanup. On Windows only the CLI process itself is stopped.

A preview Docker command that passes its time limit is stopped together with its process group, and Factory waits at most about two more seconds for its output. A child that started its own session keeps running, but no longer holds up the stage. Stopping the Docker CLI does not stop a check inside the container, so after a check passes its limit Factory removes the container and runs the next check in a new one. When `docker run` itself is cut short or ends without an answer from the Docker Engine, Factory looks for the container for about ten more seconds; if it never appears, the cleanup is reported as `unknown`, not as removed. When a stage command fails and a container may be left, its error output names it in `preview_leftover`; `serve` reports it in its result with the status `cleanup_failed` and exits with 1. Remove it with `docker rm --force <container>`.

A default `SIGTERM` or `SIGHUP` to Factory during a preview, `serve` included, stops the running Docker command and removes the container before Factory exits with 128 plus the signal number. Removal usually takes a few seconds, and more than half a minute if Docker does not answer; further `SIGTERM` or `SIGHUP` signals do not cut it short, but Ctrl-C does. If the removal cannot be confirmed, `preview_leftover` on standard error names the container. A forced `SIGKILL` cannot remove or name it (a repository test container ends and removes itself when its command ends; one that hangs is removed, once past its time limit, before the same run next runs the test), nor can Factory name it when another signal ends it right after the cleanup: check `docker ps --all` for names that start with `factory-preview-` (`dark-factory-preview-` for containers of 0.17.x and earlier).

### Synthetic and real-time lease checks

The normal tests are synthetic. They move a controlled clock through 7200 seconds, so a stage outlives its initial 180-second lease and renews it 240 times within a moment. This shows that the rules are right. It does not show how a computer behaves over that time, for example under load or during sleep.

The real-time check is skipped unless you ask for it. It runs a local child process that only waits; it calls no model and starts no container. Choose from 181 through 1800 seconds:

```sh
FACTORY_TEST_SOAK_SECONDS=240 PYTHONPATH=plugins/factory python3 -m pytest -s \
  tests/test_state.py -k real_time_worker
```

It prints one JSON line with the elapsed time, the number of renewals and failed renewals, and the smallest time that was left on the lease at a renewal. Report the two kinds of result separately: a skipped real-time check is not a pass, and a result covers only the duration and the computer it ran on.

Measured on 2026-12-24 on one Linux x86_64 container with Python 3.13.18, at commit `433d12f`: a worker of 1800 seconds outlived its initial lease of 180 seconds with 59 renewals, no failed renewal, and at least 150 seconds left at each renewal. The worker was synthetic; no real model call of that length was run. Real-time lease behavior beyond 1800 seconds has not been measured.

Issue triage keeps its existing bounded decision audit, including the selected-input and decision digests and the worker/reviewer result. Its adapter calls may also carry bounded runtime metadata labeled `issue_triage`; that label is for call records only. It does not add a workflow stage, timeout-override key, or persistence path.

A prior `BLOCK` cannot be cleared by reviewing the same stable artifact again. A changed artifact needs a fixed retry reason:

```text
factory stage requirements --repo . --run <RUN_ID> --retry-reason review_feedback_applied --allow-model-data
```

`preview` rebuilds its candidate from the approved implementation, and automatic repair does not cover it. The review commit takes its date from the base commit, so unchanged content and check results give the same artifact on every rerun, which is refused without another review and still uses an attempt. Only a changed artifact is reviewed again. The byte counts of operator scenario output and the image ID are part of the artifact, so a check whose output length varies, or a rebuilt image, can reach review again even after a reviewer-only `BLOCK`. What a rerun can do depends on why the stage was blocked, and `stop_gate.next_action` in `status` says which applies:

- Only the reviewer blocked (`stop_source` is `reviewer_only`): do not rerun. Read the review reason and start a new run.
- A check failed: rerun with `--retry-reason environment_recovered` only if the cause was environmental and has been fixed. A changed result is reviewed again.

This also holds after a later attempt failed or was interrupted: the earlier `BLOCK` stays in force and Factory keeps the review branch. One limit remains for runs blocked by an earlier release, which dated the review commit with the current time. If that release already removed the review branch, the rebuilt commit differs and the unchanged content can be reviewed once more.

The report is generated from the saved run, so after a `BLOCK` a rerun by the same Factory version builds the same report. It is refused without another review, with or without `--retry-reason`, and still uses one of the stage's three attempts. The refusal changes no earlier stage or review branch. `stop_gate.next_action` in `status` says so and tells you to start a new run. If the reviewer blocked it, it also points to `factory review-notes --repo "<REPO>" --run "<RUN_ID>"` for what the reviewer said. If a host check failed, it points to `failed_check_ids`; after a block by a host check alone there is no reviewer text. This still holds after a later attempt failed or was interrupted. A rerun is reviewed only when the installed Factory version builds the report text differently from the blocked one. A version that only changes what the report reviewer is told does not, so a run blocked by 0.18.6 or earlier with the current report text cannot pass the report after an upgrade.

One earlier change did alter the text. Versions up to 0.14 did not say that the implementation worker wrote the change summary before verification. If that summary said that the checks had not run yet, the reviewer could block the report with `report_mismatch` although the checks passed later. The report now states who wrote the text and when, so it differs from the blocked one. Continue such a run with the same recipe and options, and the reason above:

```text
factory stage report --repo . --run <RUN_ID> --recipe <RECIPE> --retry-reason review_feedback_applied --allow-model-data
```

Before you run it, look at `stages.report` in the output of `factory status`, and find the last `blocked` entry in its `history`. A retry with the wrong reason uses one of the stage's three attempts.

- `feedback_ids` or `failed_check_ids` of that entry names at least one ID: use `review_feedback_applied`, as above.
- Both lists are empty or missing: use `--retry-reason independent_evidence_added` instead.
- `attempts` of `stages.report` is already 3: this run cannot continue. Start a new run.

The report is reviewed again and can still be blocked, for example when the summary claims a result that the checks do not show.

The report reviewer is told that the host generated the report from the saved run, and that check output, source file contents, and diffs are not given, so their absence is no reason to block. It compares the report with the approved specification and preview and the recorded verification and regression results, and still blocks a report that contradicts or omits them.

Use `--events` to write content-free JSONL lifecycle events to stderr while the final command result remains one JSON object on stdout.

## Human approval

An operator may add an extra gate after an independent model PASS. The approval record binds the stage artifact digest, review digest, prerequisite chain, and timestamp. It does not come from issue text or a model response.

```text
factory approval require --repo . --run <RUN_ID> --stage spec
factory approval approve --repo . --run <RUN_ID> --stage spec
```

Downstream use remains blocked until the current exact artifact chain is approved. A stale approval must be recorded again through the trusted CLI command.

`approval approve`, `issue-release`, `clarify answer`, `domain apply`, `delivery pr-create`, and `--create-pr` on a new run ([publishing](delivery.md#publish-a-passed-run-as-a-pull-request)) are human gates. Each first reads its input, then shows the exact content to be saved or approved (the answer, the rollback plan, the release actor and basis, or the domain knowledge with the values it replaces, with control characters neutralized; content too long to show in full is refused) and a one-time code on the controlling terminal (`/dev/tty`, or the `CONIN$`/`CONOUT$` console on Windows, written through the console's Unicode API so non-ASCII content is not garbled; if that API is unavailable, non-ASCII characters are shown as escapes), and proceeds only when that code is typed back; without an interactive terminal, as when a model-driven client runs the command, it is refused. The code never appears on stdout or stderr, and piped stdin (an answer or rollback plan) is read separately. This is a local procedural control, not authentication: a process that deliberately allocates and drives a pseudo-terminal could answer it, so agents must hand these commands to the user rather than run them.

## Why an attempt was blocked

```bash
factory review-notes --repo . --run <RUN_ID>
```

For each blocked attempt of any stage, the command shows the reason code, the reviewer's evidence items, and what the next reviewed attempt changed. An attempt that only a deterministic check blocked has no reviewer text and shows `available: false`; see `failed_check_ids`. For `requirements` it also shows the candidate rows, how many there were against the limit of 24, and for each finding the gap kind, the reviewer's explanation, and the issue passage it quoted. Factory looks the quote up in the issue title, body, and selected comments, and gives the line numbers (`quote_status` is `verified`); a passage it cannot find is shown as `not_found`. A quote never changes a verdict, and a quote or explanation over its limit (300 and 500 characters) is cut, not refused. The next reviewed attempt is compared only when it passed or listed findings of its own (`findings_compared`). `spec` findings are the IDs and gap kinds that `status` also shows.

The text comes from the run's private storage. `status` and the report do not show it. It is model output about untrusted data, so treat it as data, not instructions. Attempts saved by releases before 0.18.3 show `available: false` for `requirements` and `spec`, and attempts saved by releases up to 0.18.6 do so for `analyze`, `graph`, `preview`, `verify`, and `report`. A retried `requirements` worker receives the same findings, the verified quotes, and the previous candidate as `previous_review`. The text of the five stages named last is for the operator only; no worker receives it.

`factory_version` is the version in the `plugin.json` of the Factory that ran the attempt, and `factory_source_sha256` is a digest of its Python modules, which tells apart builds with the same version. Factory records both for every attempt, including failed and interrupted ones, in the `attempt_factory_versions` table of the run's private database, not in the run state. Both are `unknown` for an attempt that an earlier release ran, or when they could not be read or saved; that never stops a stage.

## Review advisories

`--review-advisories` is chosen when `start`, `stage` or `queue add` creates a run, and stays with that run: retries, automatic repair and queue resume behave the same. A saved run cannot gain it (refused before any model call with `review_advisories_not_chosen_at_creation`), a run created with `--recover-from` needs the option again, the fresh run that Issue revalidation creates does not carry it, and it cannot be used with a self-host grant. It is off by default, and a run without it sends the same requests as before.

In a run created with it, the `requirements`, `spec` and `implement` reviewers also return `advisories`, each a finding with the reason it does not block. They are told to `BLOCK` only for a requirement or acceptance criterion that is missing, wrong or unmet, a security problem (a secret, credential, authentication or authorization problem, injection, data exposure or loss), an unsafe edit, a regression, a failed check, a violation of an explicit constraint, and what their instructions already required them to block; and to list preferences, naming and future risks as advisories. A problem in existing behavior that the candidate leaves unchanged is also an advisory, unless the change is required to alter it or to meet something it does not meet; this never covers security, secret or authentication problems, unsafe edits, or anything the candidate breaks or makes worse. The rest depends on the stage. `requirements` and `spec` still `BLOCK` an unsupported or added requirement or criterion, an ambiguous one, and a weak criterion. `implement` also blocks a missing or wrong required test, and only there are backward-compatible additions nobody asked for and unnecessary configuration or abstraction advisories. This sorting is the model's judgement, and its effect on missed defects and wrong `BLOCK`s has not been measured. Verdict rules do not change: the host never reads advisories to decide, and a `BLOCK` with nothing but advisories stays a `BLOCK`.

Advisories are kept for a passed and for a blocked attempt in the run's private database, and `factory review-notes` lists them under `advisories`. `status` and the report show only counts per stage. They are not part of `feedback_ids`, are not handed to a retry and are not sent to a model again. A review keeps at most 10, with the text cut at 500 and the reason at 300 characters; one attempt keeps those of all its implement reviews (the evidence follow-up and the second change-risk review), without exact repeats. They are screened like the other review text: an answer holding something that looks like a credential is not accepted, and a stored item that looks like one is dropped. An attempt whose review was not saved keeps none. Versions that do not know the option refuse to read such a run and do not run such a queue entry.

## Numbered Issue items

The `requirements` reviewer also receives `numbered_issue_items`: the host splits the numbered items of the Issue body (the part that was supplied; not selected comments) into sentences and sub-lines, at most 16,000 bytes. Lines that the Issue marks as out of scope (see Unverified statements) are left out, so that a listed non-goal is not asked for as a requirement. The reviewer is told to check each statement, and each state, moment and condition inside it, and to `BLOCK` with `requirement_mismatch` when one has no requirement even if the rest of its item has one. The worker is told to keep all of them. The host adds no check or stop of its own, so finding a dropped part is still the judgement of the reviewer. The split is simple text handling: an unusual list style is not split, and a run without numbered items is unchanged. No model request is added, and the saved run format is the same.

## Unverified statements

Some Issue lines cannot be shown to be true by the candidate files, changed paths, configured checks, or facts the host verifies. The `requirements` worker keeps such a line out of the requirements and lists it in `unverified_statements`, with one of four kinds: `reading_scope` (which files the author may read), `work_procedure` (how the author goes about the work), `start_point` (the commit to start from), or `scope_exclusion` (a passage that only lists what this change does not build or deal with). It never becomes a requirement or an acceptance criterion. Anything else about behavior, changed files, tests, or checks stays a requirement, including keeping existing behavior unchanged and rules about how the product must behave.

A `scope_exclusion` must be written where the Issue itself marks it as out of scope: under a heading such as `## Out of scope` or `## 対象外` (up to anything that may end the section: a heading of any level or style, a ruled line, a bold line, or a line that is not a list item and ends with a colon, also inside code or a comment), or on a line that starts, after list markers, with a label and a colon such as `対象外:` or `Out of scope:`. Headings and labels in code blocks and comments do not count. Factory refuses the attempt if the quoted passage is anywhere else. The list items under a bare `対象外:` line are not marked; use a heading for them. The `implement` worker is told not to build what these passages exclude, and the `implement` reviewer is told to `BLOCK` a change that does. That is a model's judgement; no check confirms it.

Factory looks each quote up in the Issue title, body, and selected comments and refuses the attempt if it is not there. The independent requirements reviewer must approve every listed item, or the attempt cannot pass. Whether a line really is of that sort is the judgement of these two models; the host cannot check it. The requirements reviewer is also told to block a line of one of the first three kinds, and a marked list of what is not built, when it was left inside the requirements; behavior stays a requirement even if no check can run it. A `BLOCK` can name a listed ID, and the retried worker is told which line each ID was. The `spec`, `implement`, and `preview` reviewers are told not to block because a listed line is not covered or has no evidence. Nothing else is relaxed (for `scope_exclusion`, see above).

For `start_point`, the host reads as a commit ID: 4 or more hex digits right after a word such as `commit`, `SHA`, `revision`, `コミット`, or `基点`; a further item of such a list; an ID written straight after another with `-`, `/`, `:`, `.`, `..` or `...`; 7 or more hex digits with both letters and digits; a full ID; and any other 7 or more hex digits that name a commit in the repository. Digit-only runs that are joined to other digit-only runs, as in dates, times and version numbers, and other short numbers are left alone. It resolves each one and checks with `git merge-base --is-ancestor` that it is the run's base commit or an ancestor of it, then records the number of commits between them. If it is not, or the quote names no commit that resolves, the attempt fails at `requirements` with `start_point_mismatch`, before `implement`. A Git command that fails for another reason is reported as that failure, not as a mismatch.

`status` shows `unverified_statements` with the ID, kind, status (`unverified`, or `verified` for a checked start point), the Issue lines, and for a comment its ID, never the text. The report shows the same in the section "Unverified statements". A run without such a line has neither, and its later requests are unchanged.

## Automatic repair

After a `BLOCK` of `requirements`, `spec` or `implement`, Factory repairs and reviews again in the same command. This is the default of `start`, `stage`, `issue` and `queue`. The limit stays three attempts per stage, counted over retries, resumes and repairs, and every attempt makes separate worker and reviewer requests with stage data to the model of the selected runtime, so the consent given with `--allow-model-data` covers up to three such attempts per stage. Verdict rules, `prior_block_obligation`, the refusal of an unchanged artifact and every approval stay as they are. An approval, hold or clarification that changed between two attempts stops before the next one.

`--no-auto-repair` stops at the `BLOCK`, as earlier versions did. The run does not save the choice: repeat it on every command that resumes the run. A queue entry saves it. An entry added before this setting existed stays without automatic repair; `queue add` of the same inputs still returns that entry.

This also applies to runs that were blocked before. A plain rerun of such a stage, without `--retry-reason`, now repairs it or records why it stops, where earlier versions asked for a reason. A manual retry with `--retry-reason` runs with your reason, and if it is blocked, repair continues from there.

Factory continues after the first `BLOCK`, and after a later one only if the last attempt resolved something (the reviewer cleared an earlier finding, or a deterministic check that failed now passes) or the reason code changed. The worker receives the reviewer's text as untrusted data: `previous_review` for `requirements` and `spec` (for `spec` only the notes), `rejected_attempt` for `implement`. When repair stops, the error names one of these codes. No attempt is used by the stop.

| Code | Meaning |
| --- | --- |
| `attempts_exhausted` | The stage has used its three attempts. |
| `interrupted` | An attempt ended by Ctrl-C, a signal or a lost process. |
| `same_artifact` | The repair produced an artifact that was already blocked. |
| `review_unreadable` | The reviewer's findings cannot be given to the worker, or a review said `BLOCK` in an attempt that did not keep them. |
| `nothing_to_repair` | Only deterministic checks blocked, and there is no failed check to hand over. |
| `no_progress` | Nothing was resolved and the reason code did not change. |
| `not_repairable` | An attempt failed in another way, for example a refused edit or a broken response. |

A failed [repository test](#repository-tests-and-sandbox-limits) is repaired in the same way, without a review and without the progress rule.

Read the findings with `factory review-notes` and revisit the premise (the Issue or an earlier stage). A queue entry is held with `auto_repair_<code>`. The decisions are saved with fixed codes only in the run's private database.

An attempt made by repair records `auto_repair` as its retry reason, which `--retry-reason` does not accept and which is not counted as an operator intervention. Versions before 0.18.3 refuse to read a run that contains it. Since repair is the default, this affects ordinary runs: finish a run with the build that started it, or use `--no-auto-repair` if you may need to go back to an older one.

## Premise check

Before the third attempt of `requirements`, `spec` or `implement`, however it was started, if a review said `BLOCK` in at least one of the two earlier attempts, Factory sends the model of the worker one more request with the same data. It asks for the premise that the two earlier attempts relied on, with one line quoted from a supplied file (a `source_files` path, or the Issue title or body excerpt; `spec` is given no source files). The host checks only that the quoted text is part of one line there. The stage worker then receives the statement as untrusted data and is told to question it. Reviewers do not receive it, and it changes no verdict, limit or stop. `--no-auto-repair` does not turn it off. Its model session is an author's: a review of this run that answers in that session is refused, as with a worker session. Older builds do not read this record, so they do not check it.

`status` shows `premise_check` on the stage: the `attempt`, the `statement` and `verified`. `verified` says that the quoted line exists, not that the statement is true or that the line supports it. The statement is `null`, and `verified` false, when the request failed or timed out, when the answer was unusable, or when it looked like a credential, repeated a clarification answer or copied 40 characters of reviewer text. None of these stops the attempt. The request is sent the same data as the worker, so after a failed repository test it also receives the end of the test output. A failed repository test is not a review `BLOCK`: it uses one of the attempts, so the request is made after a `BLOCK` and a test failure, but not after two test failures. When the request's data includes test output, the worker still receives the statement, but it is not saved: `status` shows `null` and `verified` false. Ctrl-C and signals act as they do in any request. The request costs one more model call, which can take as long as the worker timeout, and it is not listed in the runtime records of the attempt. The record is kept in the run's private database outside the run state, so older builds still read the run.

## Reading more files

`--workspace` is chosen when `start`, `stage` or `queue add` creates a run, and stays with that run: retries, automatic repair and queue resume behave the same, and a saved run cannot gain it later. A run created with `--recover-from` needs the option again. The fresh run that Issue revalidation creates (`--create-run`, [details](issue-intake.md)) does not carry it either, and it cannot be added to that saved run: to read more files, start another run with `--workspace`. Giving it for a saved run without it is refused before any model call. The model CLI still gets no tool. Instead, the `implement` worker may answer with an empty edit list and requests, and Factory calls it again with what it asked for.

- A request holds exact repository-relative paths (at most 8) and literal, case-sensitive search strings of 3 to 200 characters (at most 4). A search returns matching paths and counts, never text: at most 20 paths per string and 16,000 bytes in all.
- A request beyond these numbers is not served. The worker is told how many paths and strings that was, and the record counts them as `request_limit`.
- There are at most 3 such rounds, so one attempt calls the worker at most 4 times. The last call accepts only edits. Each call has the usual timeout of `implement:worker`, and each is a new model session that receives the files and results so far.
- The added files share 128,000 bytes, apart from the 256,000 bytes of the selection. A later attempt of the run is given the files that earlier attempts read from the start, within the same 128,000 bytes.
- Only text files of the pinned commit that pass the usual name and secret checks are sent. The worker is told why a path was refused: `invalid_path`, `sensitive_path`, `secret_content`, `not_utf8_text`, `not_in_pinned_text_files` (absent, or left out by analysis as binary or too large), `unavailable`, `already_supplied`, `byte_limit` or `request_limit`.
- The independent reviewer receives the same added files. Its own one-time request for unseen files still works beside them: the bytes the worker added do not count toward that request's limit. No reviewer of the run may answer in the session of any worker call of any attempt.
- `status` shows, for each `implement` attempt, `read_rounds`, `supplied_paths`, `added_bytes`, `search_term_count` and the number of refusals by reason, without file contents or search strings. The record is saved before each call, so a failed or interrupted attempt keeps it too.
- Builds that do not know the option refuse to read a run that has it, and refuse a queue entry saved with it (`binding_changed`).

### Static checks before review

When a `--workspace` run has a recipe, Factory runs the recipe's `static` checks on the `implement` proposal after it passed the edit checks and before independent review, whatever its change-risk band: `low`, `medium`, `high` or `unknown`. So a `high` or `unknown` proposal runs in the container before its reviews and before any risk approval; the approval that `preview` needs for it is unchanged. `acceptance` and `red_team` checks and operator scenarios are not run here, and the recipe's application is never started.

- Factory writes the pinned commit with the proposed edits into a temporary directory, without creating a branch, and mounts it read-only in a container that only waits. The container has the isolation and limits of `preview` (no network, read-only, no capabilities, uid 65534, 512 MiB, 1 CPU, 64 processes), and `--no-healthcheck`. The checks load code and configuration of the proposal, so unreviewed code can run inside that container.
- At most the first 8 `static` checks of the recipe run. Each keeps its own `timeout_seconds`, and all runs of one attempt share 300 seconds. When that time is used up, the checks stop, and failures that the stopped run had already found are not sent to the worker.
- When a check fails or times out, the worker is called again with the failures and its previous edits, at most 2 times. A fix that fails the edit checks or changes nothing is dropped, and the last proposal that passed them goes on. A proposal can change files that a check reads or runs; what the check then reports says nothing about the proposal. These calls are new model sessions, and no reviewer of the run may answer in one.
- Per check and stream, up to 64 KiB of output is captured and screened, and at most 4,000 bytes of it are sent (the start and the end); the failures of one run share 16,000 bytes. A stream that looks like it holds a credential is not sent. The output is untrusted data. Factory does not save it in the run state or reports. A proposal that the worker makes after it was shown failures can repeat the output in its summary, so that summary is not saved: a fixed sentence takes its place. The worker can still carry text of the output into the files it proposes.
- The results decide nothing: whatever they are, the last proposal goes to the usual independent review, and `preview` and `verify` run every check again. The reviewer is not given the results and is told that they are not evidence.
- `status` shows, under `checks` of the attempt, `stop_reason`, `fix_rounds`, `final_candidate_checked` (whether every selected check ran on the proposal that goes to review), `checks_not_run` and the `id`, `exit_code` and `timed_out` of each check of each run. `stop_reason` is one of `no_failed_check`, `round_limit`, `time_limit`, `fix_rejected`, `no_change`, `risk_band` (a band that this build does not run; it runs all four), `no_recipe`, `no_static_checks`, `check_unavailable` (a command could not be run), `snapshot_unavailable` (for example, the commit tracks a sensitive-looking file), `container_unavailable` (for example, Docker or the image is missing), `cleanup_unconfirmed` or `not_finished` (interrupted or failed). None of them is a pass.
- When the checks cannot run, the proposal goes to review without them. When the removal of the container cannot be confirmed, the attempt fails and the error names the container, which ends by itself within 6 minutes.
- A run that an earlier build created with `--workspace` runs the checks too when it is continued with this build. So does a `--workspace` queue entry that an earlier build saved, under `queue run`. Earlier builds refuse to read a run that holds `checks`.

## Retry reviews

When an independent reviewer BLOCKs a stage, the reviewer of every later attempt receives `prior_block_obligation`: the reason code of the latest BLOCK and the union of the feedback IDs recorded for every earlier reviewer BLOCK of that stage (at most 20), read from the durable attempt history so it survives an intervening failed or interrupted attempt. The reviewer must return `prior_block_resolution`, including in a graph recheck: one `cleared`, `confirmed`, or `unresolved` disposition with evidence for each earlier feedback ID, in order. PASS is accepted only when the earlier BLOCK is `resolved` and every ID is `cleared`; otherwise the response is a contract failure. A bounded audit (dispositions and an evidence digest) is saved with the review. A finding that was recorded without an ID, or in an attempt that recorded no BLOCK, is not in the list; the paragraphs below say when that happens. Deterministic check failures do not create this obligation because the host reruns the checks on every attempt. A legacy history row that predates recorded feedback IDs takes its IDs from the digest-matched review or from the prior-block record a later attempt preserved; if neither exists, the retry stops instead of reviewing with an empty obligation.

A retried `implement` worker also receives `rejected_attempt` for the latest blocked attempt: the reason code, the feedback and failed check IDs, the reviewer's evidence items and uncleared answers about earlier findings, and the rejected candidate. A file whose pinned content the worker already has is shown as a diff, or whole when the diffs would compare more than 4,000 lines. A new file is shown as proposed. Any other file of the pinned revision is only named, because its saved content would show source that the worker was not given. The candidate part is limited to 64,000 bytes: a file that does not fit is only named. All of it is untrusted data for the worker and approves nothing. The reviewer reads whole candidate files, so its evidence can quote lines that the worker was not given, although the reviewer is told to refer to IDs rather than quote. It is saved in the run's private local database, not in the run state, so `status` and reports do not show it. It is left out when the BLOCK broke its response contract (the candidate is still shown, without the reviewer's text), when a text looks like a credential, when the saved record is missing or does not match the attempt, and for a run whose BLOCK an earlier version saved. A failed or interrupted attempt in between does not remove it. An `implement` reviewer that has a `prior_block_obligation` receives the attempt number, the saved reviewer text and the rejected candidate of the same record as `previous_attempt`, under the same limits, as untrusted history. It is told to check the earlier findings first, then review the whole candidate again, and to mark each `BLOCK` evidence item `still unfixed:`, `new:` or `missed earlier:`. Factory does not check these marks. After a review `BLOCK` with findings and at least one shown candidate file, the worker is also told to start from that candidate, keep the parts the findings do not implicate and still return the complete edit list against the pinned files; of the files that are only named, those whose pinned content the worker has are to be written again from it, and the worker is told not to guess content it has not seen. From the second review `BLOCK` on, it is told to question the approach instead.

The reviewer of every stage is told to report all shortfalls it finds in one review, and on a retry to check the earlier feedback IDs first and then review the whole candidate. Each review has at most 24 evidence items of at most 500 characters, so shortfalls may be grouped. An `implement` review reports them for every requirement and acceptance criterion. Behavior that the pinned files already have and the candidate leaves unchanged is not a reason to `BLOCK` unless a requirement or criterion asks for it to change or requires something it does not meet; a requirement or criterion that the candidate does not implement, or whose required test is missing or wrong, still is. The exception does not cover security, secret or authentication problems, unsafe edits or regressions. These are instructions to the reviewer; the verdict rules and the three attempts are unchanged.

The `implement` worker and reviewer read the same selection of at most eight pinned files (a run created with `--workspace` [adds what the worker read](#reading-more-files)). The reviewer also receives `available_source_evidence`, a list of IDs and paths of the other files of the pinned analysis (program source first, at most 48,000 bytes, so a very large repository is listed only in part). If all deterministic checks passed and it answers `BLOCK` with `insufficient_context` and only IDs from that list, Factory adds those whole files after the selection and runs one more independent review, once per attempt. Nothing of the selection or of the candidate is removed. The files share the 256,000-byte limit of the selection; a file that does not fit, or that cannot be read under the usual pinned-file checks, is listed with `content: null` and an `omission_reason`. If not even that row fits, the reviewer gets its path and reason beside the selection, in `omitted_requested_source_files`. Secret, binary and sensitive files are never supplied. A failed check, another reason code, or any other value in `feedback_ids` (also a requirement ID) means no follow-up. The request IDs are not saved as review findings. Files that were supplied go to the worker and the reviewer of every later `implement` attempt of the run. With a high or unknown change risk, the second review sees them too. A self-host run gets no list and no added files. The saved review, and the run's evidence ledger, hold `evidence_retry` with `requested_paths`, `supplied_paths`, `omitted` (path and reason of each requested file that was not supplied), `retry_status` (`reviewed`, `review_failed` or `no_new_content`) and digests of both reviews. A follow-up that fails keeps the first `BLOCK`.

The `implement` reviewer is also given, without asking, unchanged pinned files that use a public name of a file the candidate changes, so more files are sent to the model than the selection. A public name is a property assigned on `window` or `globalThis`, or a JavaScript or TypeScript `export` (also `exports.name =`), as the file defines it before or after the change. Factory looks for the name as a word in the program source of the pinned analysis (no import is needed), ranks files that are not tests first and then by the number of names used, and adds at most four whole files per review call after the selection, within the same 256,000 bytes. It reads only JavaScript, TypeScript, HTML, Vue and Svelte files small enough to fit, at most 500 of them (those closest to the changed files first). Secret, binary and sensitive files are never supplied. When a file the reviewer asks for does not fit but would without these files, they give way to it. The evidence of the review holds `reference_source_audit_json` with `supplied_paths` and `omitted` (path and reason), and, when they apply, `not_searched` (files left out without reading them, such as those the analysis omitted as secret, sensitive or binary, and those too large to fit; at most 8), `candidates_over_limit` (a count) and `search_failed`. The supplied files also go to the worker and the reviewer of later `implement` attempts of the run. A search that fails is recorded, adds nothing and stops nothing. No model request is added. A self-host run gets none. Limits: element IDs, CSS classes, computed or bare global declarations and other languages are not followed, a common export name can pick an unrelated file, and the implement worker does not get these files on the first attempt.

Version 0.18.4 and earlier read such a run and ignore these records: a later `implement` attempt that they run gets only the selection, so the same `insufficient_context` `BLOCK` can repeat. Version 0.18.8 and earlier ignore `reference_source_audit_json`: their later attempts do not get the referencing files, and a report they make shows the raw item in its review table.

A stage review that breaks its response contract is never a PASS. If the response is a JSON object whose top-level `verdict` is exactly `BLOCK`, Factory records the BLOCK and drops the rest. Examples are more than 10 feedback IDs, more than 24 evidence items or one over 500 characters, credential-like text, a missing or extra field, or an invalid `prior_block_resolution`. This also applies when the Codex or Claude Code response is refused before the stage sees it, and when Claude Code refused a BLOCK and the reviewer then answered PASS in the same session.

- Factory keeps the reason code if it is a known one. Otherwise the BLOCK is recorded with the reason code that `prior_block_obligation` had for this review, so an earlier reason is not lost, or with `other` if there was no earlier BLOCK. The same applies to a BLOCK whose reason code is `none`. The saved attempt does not say that its reason code was taken over or set to `other`: `factory retrospective` still shows it with `reason_code_source: reviewer_statement`, although the reviewer did not give that code. A known reason code that does not belong to the stage is recorded as `stage_inapplicable`, and that code does replace the earlier reason, also when the BLOCK keeps the contract. Factory also keeps at most the first 10 cited IDs that are in `feedback_registry`. If only `prior_block_resolution` is invalid, the review is kept as any other BLOCK, without that field. What the reviewer wrote is not saved, shown, or sent to a later request.
- If no registered ID remains, `feedback_status` is `unidentified` and the BLOCK adds no ID to `prior_block_obligation`. The next reviewer must still return `resolved` with evidence for the reason code, but no specific finding has to be cleared.
- A graph recheck that returns BLOCK without usable answers clears nothing: every ID under recheck is recorded as `unresolved`.
- A broken `analyze` request for more evidence retrieves nothing and keeps no IDs. If the follow-up review after such a request breaks its contract, the BLOCK that made the request stays.

No BLOCK is recorded when the verdict cannot be read or trusted: an answer that was read in full but is not valid JSON and shows no verdict, a missing verdict, a timeout or a failure before the answer arrived, or a session that was not isolated (it offered or used a tool, or fell back to another model). That attempt is `failed`, not `blocked`. No BLOCK is recorded either when `SIGKILL` ends the attempt before the review is saved (it becomes `interrupted` once the stage runs again), an attempt that lost its ownership saves nothing ([details](#when-factory-stops-a-child-process)), and the result may fail to be saved, for example on a full disk (see below). In all these cases a later review can PASS without an obligation from that attempt. A BLOCK over the 2 MiB response limit is recorded, as long as it can be read within 8 MiB.

If the BLOCK had arrived when Ctrl-C, `SIGTERM` or `SIGHUP` stopped the review, the attempt is `interrupted` and `status` shows `review_blocked: true` for it. The same applies when the interrupt or an error of Factory comes after the review, but before its result is saved; after an error, such as an approved Issue input that changed during the review, the attempt is `failed`. The reason and the feedback IDs are not kept. Every later reviewer of that stage must resolve this BLOCK in `prior_block_resolution`: under the reason code of the latest recorded BLOCK of that stage, if there is one, and otherwise under `other`.

Factory may not get the whole answer of a review. Unless it read a BLOCK, the verdict is then unknown, and Factory does not guess it. This happens when:

- the pipe is not at its end one second after the model call was stopped or failed, for example because a process outside the group of the CLI holds it, even if a complete PASS had arrived;
- the CLI wrote more to standard output than Factory keeps (2 MiB for Codex, 8 MiB for Claude Code), or the response file of Codex is larger than 8 MiB;
- the CLI wrote more events than Factory reads (8,192 lines for Codex, 65,536 for Claude Code), even if a BLOCK is among them;
- one line of the events is broken (not JSON, cut off, not UTF-8, or no event), because it may have been the answer. Text from a CLI that never began a session, such as an error message, does not count;
- the pipe or the response file could not be read, Codex ended normally without a response file, or it completed its turn and its answer is nowhere;
- the review says BLOCK, but its session had answered before, or its events do not show exactly one valid session ID. Factory read the BLOCK, but such a session proves nothing. Issue triage records a BLOCK from the session of the author as a BLOCK instead. Without a BLOCK, such a session fails the attempt, and the review can run again;
- Codex said BLOCK, then gave a PASS as its last answer, and that PASS contradicts itself (for example a reason code other than `none`, or IDs that a PASS may not have);
- Codex said BLOCK in its events, its response file holds a PASS, and the last message in the events is not a usable PASS too (for example, that message is the BLOCK). Nothing then shows which one is the last answer.

In these cases:

- The attempt of a stage is saved as `failed` or `interrupted`, and `status` shows `review_unread: true` for it. If an `analyze` review said BLOCK to ask for more evidence, and the answer of its follow-up review could not be read, the attempt is `blocked` with the reason and the IDs of that BLOCK, and also shows `review_unread: true`. The guidance of `status` is then `review_unread` with no attempt left, whatever a later attempt or stage shows. It is in `stop_gate`, or at the top level of the status if another version completed the run and there is no `stop_gate`. This run cannot run the stage again: nothing can show what the review said, and a later PASS would hide it.
- Issue triage saves the decision as `provisional` without a verdict, and `status` shows `review_unread: true` in `issue_intake`. The same run does not ask again, and `factory issue-release` refuses to release the decision, also when its author chose `hold`. Version 0.15.0 does not refuse this.
- A CodeKB draft stops with `review_unread` when the same command runs again. `--restart` discards the saved answers and begins a new draft.

The run or the draft stays stopped. A new run, or a new draft with `--restart`, is separate work: it takes over neither the unknown verdict nor any obligation. It does not settle that review, and it can bypass this stop, so do not treat it as a safe recovery. This version has no way to lift the stop with evidence.

Version 0.15.0 does not know this stop. It can run the stage again, or release the decision and triage again, and record a PASS in the same run. This version still finds the unread review in the history, of a stage or of Issue triage: it starts no further stage up to `report`, the Issue gate stays closed with `issue_review_unread`, and `factory delivery` issues or accepts no receipt, plan or provider record for the run (`review_unread`), nor does it issue a self-host receipt. A stage that already passed is still returned and can be shown, for example with `factory serve`. This version cannot stop what 0.15.0 itself finishes.

The first Ctrl-C, `SIGTERM` or `SIGHUP` during a stage or Issue triage ends it. Factory ignores the ones after it until the result is saved.

If the result of a stage or of Issue triage cannot be saved, a message on stderr says so (`could not be saved`), after an error as well as after an interrupt. After a signal, the exit code stays that of the signal. A review may then have said BLOCK, or its verdict may be unknown, without any record of it. Neither the next review in this run nor a new run is told, so do not take a later PASS as an answer to it. The stage may still show as `running`. There is no such message in these cases, among others:

- `SIGKILL` or a power failure ends the process.
- `factory queue run` started the work, and it ended with an error. The queue holds the entry, but does not show the message.
- `scripts/factory_issue_triage.py` ran the triage.
- An interrupt comes at the very moment when Factory begins to handle a result that could not be saved, or when the model call of an Issue triage review returns. The window is very short, but the answer of that review can be lost.

A review whose text contains a lone surrogate (half of a UTF-16 pair, such as `\ud800`) cannot be saved as UTF-8. If it says BLOCK, Factory records the BLOCK without that text, as for any other BLOCK that breaks its contract.

Versions up to 0.15.0 saved every BLOCK that broke its contract as `failed` with `response_contract`. Treat such an attempt, and any other `failed` attempt with that class, as an unresolved BLOCK, and check the artifact yourself. A new run is separate work: it takes over neither that attempt nor any obligation, so it does not settle a possible BLOCK. The reviews of Issue triage, of requirements clarification questions, and of the CodeKB draft have no reason codes or feedback IDs. A BLOCK that cannot be used is kept as follows:

- A CodeKB draft [keeps it](codekb.md#作成とレビュー) as a BLOCK without a reason.
- Issue triage saves the decision as `provisional` with `review_verdict: BLOCK` and a fixed text as its rationale. The same run does not ask again. This includes a BLOCK that arrived before Ctrl-C, `SIGTERM` or `SIGHUP` stopped the review. After `SIGKILL` nothing is saved.
- A clarification review that says BLOCK, in whatever form, ends the `requirements` attempt as `failed`. `status` shows `clarification_review_blocked: true` for that attempt; its `failure_class` stays `unknown`, so that 0.15.0 can still read the run. Its reason is not kept. Every later review of `requirements` in this run is told how many earlier ones said BLOCK, and to judge the whole candidate anew. This includes the ordinary review, which is the only one when the new candidate has no question and no typed rules. A later review can still answer PASS for the same candidate. A usable BLOCK that 0.15.0 or an earlier version saved is counted too. Those versions saved one that broke its contract as `response_contract`, which does not show whether it said BLOCK, so it is not counted. If this review runs in the same session as the author of the candidate, the attempt fails. A session that is not independent is not trusted either way, so after a BLOCK the verdict is unknown and the run stops as described above.

An answer that cannot be used also counts as a BLOCK when it says so in another way: a verdict such as `block`, `BLOCK ` or `["BLOCK"]`, the key `Verdict`, a verdict inside another object, a list, or a value that is JSON text, or an answer that is only the word. Any verdict other than PASS (or `supported`) counts. The word in prose, under another key, or in JSON text with other text around it does not. A stage records such a BLOCK without a reason or IDs unless its top-level `verdict` is exactly `BLOCK`.

If Claude Code refused a BLOCK and the reviewer then answered PASS in the same session, the BLOCK stands in every review. The same applies when the CLI gave a BLOCK and the call then failed or timed out, with either CLI. The two CLIs differ when a session completes normally: with Codex, Factory takes the last answer, so a usable PASS, both as the last message in the events and in the response file, counts even if an earlier message of that session said BLOCK, and `status` does not show that BLOCK. With Claude Code, the BLOCK stands. If the last answer of Codex is missing, broken or not usable, the earlier BLOCK counts: it is recorded, or the verdict is unknown and the run stops as described above. Whether a real Codex session gives a BLOCK and then a PASS is not verified.

A review can name a finding only by an ID in `feedback_registry`. A valid ID has at most 64 characters, starts with an ASCII letter or digit, and then has only ASCII letters, digits, `.`, `_`, `:`, and `-`. An edited file is listed only if its path is a valid ID. A graph file is listed as `file:<path>` with the same characters but up to 80 of them; one of 65 to 80 characters is listed but cannot be named, because Factory treats it as no valid ID. A file in a subdirectory has no ID. A `BLOCK` that names a value that is no valid ID, such as a path with `/`, is recorded without that value; if no ID remains, its `feedback_status` is `unidentified`. An `analyze` review that asks for more evidence with such a value gets none, and all its IDs are dropped. A `PASS` with such a value still fails the attempt.

A value that has the form of a valid ID but is not in the registry has a stronger effect. If a `BLOCK` that keeps the contract names one, or names an ID twice, all its IDs are dropped, including the registered ones, and `feedback_status` is `unidentified`. For a `requirements` review with `requirement_mismatch`, this applies to every ID that is not a requirement of the reviewed artifact, also when the BLOCK breaks the contract. The BLOCK still counts, but the next reviewer does not have to clear a specific finding from it. A BLOCK that breaks the contract in an `analyze` review with `insufficient_context` also loses all its IDs. In all other cases, a BLOCK that breaks the contract keeps its registered IDs, and so does a BLOCK from a graph recheck.

When implementation stops, look for `stages.implement.diagnostic` in `status`. For a reviewer’s `requirement_mismatch`, `targets` links each unambiguous approved criterion ID to its requirement ID and its one-based position in `acceptance_mapping.requirements`. Read that row against the approved specification. Only deterministic failures appear in `failed_checks`. An empty list means the reviewer alone blocked the proposal.

For `edit_rejected`, `check` identifies the validation rule. For example, `duplicate_full_path` with `positions` of `[1, 3]` means the first and third entries in the original list both target the same file for replacement or deletion. Combine them into one full edit. Alternatively, use only partial edits on that file, each with unique original text and no overlap. The diagnostic adds no paths or proposal text. It applies only to the latest attempt and leaves the retry limit unchanged.

## Preview lifetime and residue

`serve` starts a loopback-only preview owned by the run ID and stops it after the requested TTL, at most 24 hours. Container labels identify the exact owner and expiry. Cleanup status is returned by the command. `status` reports bounded branch, snapshot, and run-owned container residue; it never cleans up containers belonging to another run.

Approved snapshots live in the private run directory under `codekb/state/.git/` of the main worktree so changing or cleaning the system temporary directory does not remove them. A missing approved snapshot is reported in status; rebuild preview in a fresh run rather than treating the missing bytes as approved.
