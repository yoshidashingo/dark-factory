# Issue intake and local queue

Issue triage is a read-only decision step. It returns `adopt`, `hold`, or `reject`; a separate worker and reviewer session must agree before an `adopt` opens the implementation gate. The issue and selected comment text are untrusted data. They do not grant tool access or approve edits.

## Normal run flow

Start a run through `graph` to bind the issue without beginning requirements or specification work:

```sh
factory start --repo <REPO> --issue <OWNER/REPO#NUMBER> --through graph --allow-model-data
```

Resume through a later stage. Before `requirements`, the CLI records the worker decision and independent review. A reviewed `adopt` continues. `hold`, `reject`, a missing or mismatched review, or a long body without an operator selection pauses the run. Retrying the same run reuses its saved decision; it does not silently ask the model again.

```sh
factory start --repo <REPO> --run <RUN_ID> --through <STAGE> --allow-model-data
```

`factory stage requirements` and `factory stage implement --repo <REPO> --run <RUN_ID> --allow-model-data` check the same decision before they start their stage, so running a stage directly does not bypass triage. Resuming requirements after a saved clarification reuses the decision that preceded the question. The Python workflow API enforces the same gate before the producer or worker can create edits.

## Long issue bodies

The full issue body digest and original character length are recorded. Bodies up to 12,000 characters are included whole automatically with their exact `[start, end)` range in the decision evidence. Longer bodies include the first 4,000 characters by default; choose at least one additional bounded range from the rest, or explicitly choose HOLD:

```sh
factory start --repo <REPO> --run <RUN_ID> --through requirements --allow-model-data \
  --issue-body-range 4000:6000 --issue-body-range 12000:13000

factory start --repo <REPO> --run <RUN_ID> --through requirements --allow-model-data \
  --issue-hold-truncated
```

Ranges use zero-based, end-exclusive character offsets. The 12,000-character selected-body limit and 64,000-byte total triage context limit still apply. The selected ranges, body length, and SHA-256 are bound into the intake digest and included with requirements/specification context. For longer bodies, a later acceptance condition outside the selected ranges remains unseen and the decision must stay on HOLD until the operator selects it.

## Selected issue comments

Comment IDs must be explicitly selected. Reads are limited to those IDs, to ten comments, 8,000 characters per comment, and 24,000 characters total. The stored evidence includes the canonical issue URL, comment permalink, created/updated timestamps, fetch time, selected IDs, and body digests. A changed comment or selection order changes the intake digest. Comment text remains untrusted data.

For offline use, provide a fixture containing `issue_url`, `retrieved_at`, and `comments` with each selected comment's `id`, `issue_url`, `html_url`, `created_at`, `updated_at`, and `body`:

```sh
factory start --repo <REPO> --run <RUN_ID> --through requirements --allow-model-data \
  --issue-comment-id <COMMENT_ID> --issue-comments-fixture <COMMENTS.json>
```

If no fixture is supplied, the explicitly selected IDs use read-only `gh api` requests. No comment is fetched unless its ID is selected.

## HOLD release and fresh review

An operator release records an actor, basis, timestamp, prior decision ID, and prior input digest. `issue-release` and the standalone `factory_issue_triage.py release-hold` are human gates: each shows the release actor and basis with a one-time code on the operator's own interactive terminal and refuses to run without it, so a model-driven client cannot release a HOLD by itself. This is a procedural control, not authentication. The `--actor` value is still an operator-declared label, not an authenticated identity. The release alone never opens the implementation gate. Run fresh worker and reviewer sessions after the release:

```sh
factory issue-release --repo <REPO> --run <RUN_ID> --decision-id <DECISION_ID> \
  --actor <OPERATOR> --basis <REASON>

factory start --repo <REPO> --run <RUN_ID> --through requirements --allow-model-data \
  --issue-redecision-after-release <RELEASE_ID>
```

For a long body, repeat the saved `--issue-body-range` selections. A fresh redecision that remains `hold` or becomes `reject` is appended as another history entry; earlier decisions and release events remain recorded. One decision can be released once. A later HOLD can receive its own release.

The standalone `scripts/factory_issue_triage.py` command is the read-only pilot and local operator tool. It can also release a HOLD, compare a run with a local branch, diagnose dependency fixtures, and inspect/claim/finish the local queue. Its triage mode requires `--allow-model-data`; fixture tests use injected agents and make no model or network call.

```sh
python3 scripts/factory_issue_triage.py triage --repo <REPO> --issue <OWNER/REPO#NUMBER> \
  --issue-fixture <ISSUE.json> --allow-model-data

python3 scripts/factory_issue_triage.py release-hold --repo <REPO> --run <RUN_ID> \
  --decision-id <DECISION_ID> --actor <OPERATOR> --basis <REASON>
```

## Revision revalidation

Compare a saved run's pinned commit with an explicit local branch. The read-only result is `same`, `advanced`, `diverged`, or `unavailable`:

```sh
python3 scripts/factory_issue_triage.py revalidate --repo <REPO> --run <RUN_ID> --target-ref main
```

Only an explicit `--create-run` on an advanced branch creates a fresh run. It is pinned to the observed branch commit and carries no issue binding, approvals, or prior stage decisions. The old run and its evidence remain unchanged. A new issue binding and independent triage are required.

## Dependency diagnosis

Provide repo-qualified IDs in `owner/repo#number` form and list prerequisites under `depends_on`. The diagnosis marks open prerequisites as blocked, missing prerequisites as unresolved, and strongly connected dependency cycles as cyclic. Only independent, unblocked open issues appear in `execution_order`; the command does not run them.

```json
{
  "issues": [
    {"id": "example/app#17", "state": "OPEN", "depends_on": ["example/app#3"]},
    {"id": "example/app#3", "state": "OPEN", "depends_on": []}
  ],
  "completed": []
}
```

```sh
python3 scripts/factory_issue_triage.py dependencies --input <DEPENDENCIES.json>
```

## Local queue

The queue uses the canonical repository identity, normalized issue ID, pinned base commit, and explicit rerun generation as its deduplication key. Enqueueing and inspection are local operations. Claims use a transaction, configured parallel width, attempt limit, and expiry lease. Claiming does not start a Factory run or bypass its issue-decision gate.

```sh
python3 scripts/factory_issue_triage.py queue add --repo <REPO> --issue <OWNER/REPO#NUMBER>
python3 scripts/factory_issue_triage.py queue add --repo <REPO> --issue <OWNER/REPO#NUMBER> --rerun
python3 scripts/factory_issue_triage.py queue list --repo <REPO>
python3 scripts/factory_issue_triage.py queue claim --repo <REPO> --parallel-width 2 --lease-seconds 300
python3 scripts/factory_issue_triage.py queue finish --repo <REPO> --queue-id <QUEUE_ID> \
  --lease-token <LEASE_TOKEN> --success
```

### Automatic dispatch

Use the installed CLI to pin an issue to the current checkout and a target stage. The issue must belong to the repository. Recipe and fixture files must be outside the repository and are bound by content hash.

```sh
factory queue add --repo /path/to/repo --issue example/project#12 --through report --recipe /path/to/recipe.json
factory queue list --repo /path/to/repo
factory queue run --repo /path/to/repo --batch 4 --parallel-width 2 --allow-model-data
```

If #12 stops for approval, use the normal Factory approval and resume commands, then reconcile the saved run. After its verified candidate is integrated into the checkout, register the dependent against that new base.

```sh
factory queue add --repo /path/to/repo --issue example/project#13 --depends-on example/project#12
factory queue run --repo /path/to/repo --batch 4 --allow-model-data
```

Adding and listing are local. Running requires explicit consent to send bounded stage data to the configured model. A batch runs sequentially. The width limits simultaneous claims across dispatcher processes and manual claims in the same queue. The batch and width are bounded to 1–64. `--agent-timeout STAGE:ROLE=SECONDS` changes the time limit of the model calls of that stage and role for this batch only; see [timeouts](runtime-controls.md#timeouts-attempts-and-progress).

The ordinary Factory issue decision, independent reviews, clarification and operator approvals remain in force. A stopped run is held with a reason and its run ID. Independent entries can continue. Only failures before a run ID is bound are retried automatically in later batches, up to `--max-attempts` (default 3). A run with uncertain execution is never automatically restarted. An interrupted dispatcher is detected by its process lock on the next queue run and held for inspection. A surviving child may still be running.

Dependencies require a verified report and a candidate commit already integrated into the dependent base. Passing requirements alone does not satisfy a dependency. After integration, enqueue the dependent against the new base if its old pin is stale. Cycles and excessive dependency graphs are held for correction. Explicit `--rerun` creates a new generation only when the prior automatic entry permits it.

After inspecting a held run, use the ordinary Factory commands and required approvals to resume it. Once the original target has passed with the pinned inputs, use `factory queue reconcile --repo /path/to/repo --queue-id QUEUE_ID` to verify the saved evidence and mark it done. Reconciliation never invokes a model or approves a gate. If no run ID exists or the inputs changed, inspect the binding and add a correctly pinned entry instead. If a stopped entry is already bound to a run and its recipe or fixture has to change at the same base, confirm that none of its processes is still running, then use `factory queue abandon --repo /path/to/repo --queue-id QUEUE_ID`. A person must confirm it with a one-time code on an interactive terminal. The saved run is kept, and `factory queue add --rerun` then accepts the replacement.

The standalone manual queue remains available for existing entries. Automatic entries cannot be claimed or finished manually. Manual claims now prioritize untouched work over retries. Manual leases retain their existing expiry behavior.

## Local evidence and verification

Decision history, release events, bounded intake snapshots, revision links, and queue rows live in `issue-intake.sqlite3` under the repository's Git common-directory `dark-factory` state directory. The eight built-in stage records are unchanged. `factory status` projects the current decision gate without model calls or creating this database when none exists.

Run the focused local tests with:

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=plugins/factory /opt/homebrew/bin/python3.14 \
  -W error::ResourceWarning -m unittest discover -s tests -p test_issue_intake.py
```

## Declared repository file scope

For ordinary software changes, name repository-relative directories or globs
in the issue title or body using backticks. A trailing slash selects all tracked files below a
directory. A glob uses `*` and `?` within one path component and `**` for
zero or more directory levels. For example, use `docs/knowledge/`, `src/**/*.py`, or `src/module?.py`. Overlapping
declarations select each file once, in deterministic path order.

Selection uses the run's pinned Git revision. Dirty and untracked files are
excluded. The requirements and implementation workers and their independent
reviewers receive the same selected file contents. This scope does not grant
edit permission or override path, secret, approval, or self-host restrictions.

The ordinary source context remains limited to eight files and 256,000 bytes of
serialized UTF-8 JSON. All declared files and mandatory business-rule sources
must fit together. An approved self-host grant has its own existing exact-path
scope of up to 12 paths and its existing byte limits. The ordinary eight-file
selection limit does not replace the grant's scope or its safety restrictions.
Unmatched declarations, inaccessible or unsafe files, and incomplete selections
stop the affected requirements or implementation step with
`issue_scope_incomplete`. A failure while preparing the worker's context stops
before its call. A later failure while preparing review context can occur after
the worker has returned. The CLI and run status provide a bounded reason,
counts, and safe path names when available. Sensitive names and contents are
withheld. An existing run cannot bypass this check by starting implementation
directly. Split the issue into smaller independently scoped changes, correct
unmatched paths, or use the approved self-host process where applicable. Bind
the corrected issue in a fresh run and repeat triage and review.

The scope parser uses the selected issue text. Select all needed body ranges
before the first triage. For a long body, the default prefix is included and
additional ranges may be supplied with `--issue-body-range START:END`. Each
declaration must fit completely within a selected contiguous range. Overlapping
or adjacent ranges are merged. Once `adopt` is recorded, retrying triage with
additional ranges reuses the saved decision and does not change its selection.
If a needed declaration was omitted, start a fresh run, bind the issue, and
include the corrected ranges in the initial triage and independent review
before starting requirements. URLs and ordinary prose do not grant scope.

The supported syntax is a repository-relative directory ending in `/`, or a
glob containing `*` or `?` and a path separator or filename suffix. Standalone
file names and newly created files are outside this enumeration. Use backticks
to make boundaries clear. References, excluded paths and URLs can be ambiguous
in prose. The parser recognizes a limited set of English and Japanese
expressions and cannot interpret arbitrary natural language. Prefer one explicit
scope declaration per line and review the issue for completeness before running.

The parser accepts up to 32 directory or glob mentions per issue before
deduplication. Repeated mentions and inline exclusions or references count
toward this limit. Mentions under an excluded heading such as `## Out of scope`
do not count until the next heading within the same contiguous selected range.
An approval gap resets the heading. Exceeding the limit stops requirements
with `invalid_declaration`. Consolidate the declarations or split the issue
before starting a fresh run.

Declaring `docs/` includes all matching tracked descendants. A prose exclusion
such as “except `docs/old/`” does not subtract that subtree from the declared
directory. List the needed child directories or patterns explicitly instead.
Declared paths take priority in the source context. If slots remain, the
existing ranking may include other related files.
