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

## Local evidence and verification

Decision history, release events, bounded intake snapshots, revision links, and queue rows live in `issue-intake.sqlite3` under the repository's Git common-directory `dark-factory` state directory. The eight built-in stage records are unchanged. `factory status` projects the current decision gate without model calls or creating this database when none exists.

Run the focused local tests with:

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=plugins/factory /opt/homebrew/bin/python3.14 \
  -W error::ResourceWarning -m unittest discover -s tests -p test_issue_intake.py
```
