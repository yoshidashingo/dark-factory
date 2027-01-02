# Local delivery evidence

Factory can export a portable verification receipt, prepare an offline Draft PR
plan, and exercise the provider input contract with a local adapter. The
`receipt`, `verify`, `pr-plan` and `provider` commands read local Git and run
state only; they do not contact GitHub or another provider. Only
[`pr-create` and `--create-pr`](#publish-a-passed-run-as-a-pull-request) publish.
[`pr-status`](#follow-up-the-pull-request) reads GitHub and writes nothing.

## Verification receipt

After `verify` passes, export a versioned JSON receipt:

```sh
factory delivery receipt --repo . --run RUN_ID > receipt.json
factory delivery verify --repo . --run RUN_ID --receipt receipt.json
```

If the run used an operator scenario, add `--holdout-scenario PATH` to each
delivery command so Factory can compare the current file to the approved digest.

The receipt binds the run, GitHub repository, base revision, candidate ref and
commit, candidate tree, normalized recipe, immutable image, exported snapshot,
verification checks, and reviewed stage digests. When an operator scenario was
approved, its digest and results are included as well. Local verification
rereads the candidate ref, preview snapshot, receipt, and saved review chain.
Unknown versions, altered checks, mismatched identities, and digest changes are
rejected.

The receipt digest detects accidental changes. It is not a signature or an
attestation and does not establish who created the receipt or whether the local
Factory executable was trustworthy. It records only evidence available in the
approved local run.

New receipts use version 2. They include the host-generated change-risk report,
the exact selected regression evidence, the approval outcome, and the rollback
plan digest when high or unknown risk required human approval. The rollback
plan text is not included. Supply it when approving the implementation stage:

```sh
factory approval approve --repo . --run RUN_ID --stage implement \
  --recipe PATH --rollback-plan -
```

Use the recipe that the specification was approved with. The `-` value reads
bounded plan text from standard input. A version 1 receipt
remains readable for its own schema and digest, but cannot verify or serve as
proof for a current run; current-run verification requires a version 2 receipt
bound to the current risk assessment and regression evidence.

## Receipts after a recovery or an interruption

A run whose verification failed never gets a receipt. When you start a new run
with `--recover-from OLD_RUN`, the new run keeps a reference to the old one for
explanation only. It takes over no approval, review, or check result, and it
needs its own passing `verify` before it can issue a receipt:

```sh
factory delivery receipt --repo . --run NEW_RUN > receipt.json
factory delivery verify --repo . --run NEW_RUN --receipt receipt.json
```

- If Factory ends before the result of `verify` is saved, there is no receipt to
  issue. Run `verify` again; the interrupted attempt stays in the history.
- If Factory ends after the result is saved, a new process can issue the receipt.
  You do not need to run `verify` again.
- A receipt belongs to one run. Checking it against the old run, or against
  another passed run on the same base, fails with
  `Receipt run ID does not match the requested run.`
- A receipt that contains the result of another run, a moved candidate ref, or a
  changed operator scenario also fails. If you put the original ref or scenario
  back, the same receipt is valid again.

Both commands only read. Repeating them, or failing, changes no stage, review,
approval, or candidate ref. On a refusal, standard error holds one JSON object.
`message` gives the reason and `run_id` names the run you asked about. Where the
way out is known, `reason_code` and `next_action` give it:

| `reason_code` | What to do |
| --- | --- |
| `run_not_ready` | Verification is unfinished or failed, or an approval is missing. `factory status` shows which. Complete it, then repeat the command. |
| `receipt_of_another_run` | Check the receipt against the run that issued it, or issue one for the requested run. |
| `receipt_not_current` | The file is damaged, edited, older than the saved run, or judged by older risk rules. Issue the receipt again. If the saved run is outdated too, that command answers `new_run_required`. |
| `candidate_ref_changed` | The candidate branch was moved or deleted. Point it at the reviewed commit again, or start a new run for a different candidate. A new receipt or another `verify` does not help. |
| `scenario_mismatch` | Use the unchanged scenario file that was approved, or start a new run for a different one. |
| `review_unread` | The verdict of a stage or Issue triage review of this run is unknown and may have been BLOCK ([details](runtime-controls.md#retry-reviews)). `factory status` shows where. Do not deliver this run. This version has no command that settles that review, and a new run does not settle it either. |
| `new_run_required` | The saved run can no longer prove the change, for example because its snapshot is missing or older risk rules judged the run itself. Start a new run. |

To put a moved or deleted candidate branch back, take `branch.name` and
`branch.commit` from `factory status` and run
`git branch --force BRANCH_NAME COMMIT`. Git refuses this while that branch is
checked out, so switch to another branch first.

The receipt does not name the old run. `factory status --run NEW_RUN` shows it
under `recovery`.

## Independent operator scenario

Pass `--holdout-scenario PATH` before approving the `spec` stage, and pass the
same file again for `preview`, `verify`, `serve`, or delivery commands. The
scenario file must be outside the target repository and uses this version 1
shape:

```json
{
  "schema_version": 1,
  "files": [
    {"path": "tests/checkout.py", "content": "# operator-authored test\n"}
  ],
  "checks": [
    {
      "id": "checkout-acceptance",
      "category": "acceptance",
      "description": "Check the checkout response.",
      "file": "tests/checkout.py",
      "argv": ["python3", "-I", "/factory-holdout/tests/checkout.py"],
      "timeout_seconds": 30
    }
  ]
}
```

Each check runs using its operator-selected argv in the existing isolated
Docker preview; the command must name its pinned scenario file under
`/factory-holdout/`. Scenario files are copied from the operator JSON to a
separate, temporary, read-only
`/factory-holdout` mount. Candidate files remain under `/workspace`; equal
filenames cannot replace the mounted operator bytes. The container keeps its
existing no-network, non-root, read-only-root, resource, and cleanup controls.
The selected preview image must contain the interpreter named by each scenario
command. Python scenarios run with isolated mode enabled.
Only check IDs, categories, outcomes, and bounded process metadata enter saved
run state; scenario source and commands are not sent to worker or reviewer
models. `serve` rereads the supplied scenario, compares its digest to the
approved chain, and reruns it before opening the loopback URL.

This is an operator-authored executable test boundary, not a proof that a test
is complete or that candidate code cannot infer its contents at runtime. Keep
scenario files inert, bounded, and suitable for execution in the preview image.

## Offline Draft PR plan

```sh
factory approval require --repo . --run RUN_ID --stage verify
factory approval approve --repo . --run RUN_ID --stage verify
factory delivery pr-plan --repo . --run RUN_ID \
  --target-repository OWNER/REPO --target-ref main --target-sha BASE_SHA
```

Factory checks the current local target ref and SHA, source repository,
candidate ref and SHA, passing verification chain, receipt digest, and any
configured operator approval. Before planning, explicitly require and approve
the `verify` stage with `factory approval require` and `factory approval
approve`. It saves `draft-pr-plan.json` in the run directory.
Repeating the same request returns the same plan; a different request for that
run is rejected. This creates no remote pull request and invokes no remote
bridge.

## Publish a passed run as a pull request

```sh
factory delivery pr-create --repo . --run RUN_ID [--base BRANCH] [--title TITLE] [--ready]
```

Add `--holdout-scenario PATH` if the run used one. The command pushes the
reviewed commit to `factory/RUN_ID` on the `origin` repository and opens a
draft pull request (`--ready`: not a draft). It never merges, deletes, reopens
or overwrites a branch, and Factory never deploys.

> **Warning.** Pushing a branch can run model-written code in the repository's
> CI, with CI's permissions and secrets. A draft does not prevent this. Check
> which workflows react to pushes and pull requests before you confirm.

It refuses unless all of this holds:

- All eight stages passed with a `PASS` review, no operator approval is missing
  or stale, and `delivery receipt` would succeed (including a current
  high-risk approval and the business rule check). Self-host runs are refused.
- `origin` is a `github.com` repository, `gh` is signed in, and Git is 2.32 or
  later (older versions ignore `GIT_CONFIG_GLOBAL`, which keeps your global
  configuration out of the push).
- The tip of the base branch (`--base`, otherwise the default branch) on GitHub
  is the commit the run is pinned to. If it moved, start a new run.
- The candidate is one commit on that base with the verified tree.
- `factory/RUN_ID` does not exist on GitHub, unless this run pushed that commit.

You then type the code shown on your terminal. The screen shows the repository,
its visibility, the base, the commit, the changed files, the risk band, the
title and the body. There is no option or environment variable that skips it.

The title is the Issue title plus `(#N)` for a run bound to a live GitHub
Issue of the `origin` repository. In the Issue title, links, `#N`,
`owner/repo#N`, `GH-N` and `[skip ci]`-style tokens are changed so that they
link nothing, close nothing and do not switch CI off; only the appended `(#N)`
stays. Other runs, including `--issue-fixture` runs, need `--title`; fixture
text is not published. The body lists only `Refs #N`, the run ID, base,
candidate and tree SHAs, the receipt digest, check IDs with outcomes, the risk
band, the stage review verdicts and a line saying a person must review it. The
Issue body, review text, report, logs, rollback plan, answers, local paths and
preview URL are not included. If the recipe waived the repository test, the
body says so in one fixed line; a test that ran appears as its recipe check. The
waive reason and test output are never included. A title or body that matches a secret pattern is
refused, and `@` is replaced with the full-width `＠` so nobody is mentioned.

The push uses `gh auth git-credential` from a temporary repository, so the
target repository's configuration and hooks do not apply, and your global and
system Git configuration are ignored too (a proxy or CA must come from the
environment, for example `HTTPS_PROXY` or `GIT_SSL_CAINFO`). Factory does not
read, store or log a token. Workflow files are only accepted if your `gh` token
may change workflows.

Running the command again returns the open pull request, or continues after an
interrupted attempt. A closed or merged pull request from the branch is not
replaced. `base_moved: true` in the result means the base moved after the
check; `null` means it could not be looked up. A refusal prints a
`reason_code`. If the repository does not support draft pull requests
(`draft_unsupported`), run the command with `--ready`.

### Choose publication when the run starts

```sh
factory start --repo . --issue 123 --recipe PATH --through report \
  --allow-model-data --create-pr [--pr-base BRANCH]
```

Before any model call, Factory runs the `gh`, `origin` and base checks, shows
the repository, visibility, base, the warning above and the workflow files
under `.github/workflows` that a push, a new branch, a pull request or a
`workflow_run` may trigger (best effort: branch and path filters are not
evaluated, and other CI is not listed), shows the pull request title when
`--issue` is given, and asks for the terminal code once. `stage analyze` that
creates a run accepts the same flag; no title is known then. The choice is
signed with the runtime key, so `--create-pr` needs macOS or Linux and a key
directory only you can read; otherwise it stops with `signing_key_unavailable`
before asking for the code. A saved run cannot be opted in, and `queue` never publishes.

When a later `start`, `stage`, `issue` or `approval approve` command leaves the
run fully passed, Factory creates the draft pull request without asking again.
The result is printed to standard error as `{"create_pr": ...}`. All conditions
above apply. It also leaves the run for manual `pr-create` when:

- more than 24 hours have passed since the confirmation;
- `origin`, the repository's visibility or default branch, or the title shown at
  the start differs from the one recorded;
- the change edits `.github/workflows` or `.github/actions`;
- a high-risk approval was not given on a screen that announced the publication
  (`approval approve` shows that notice for a run that opted in);
- the run has no live Issue title, or a required `--holdout-scenario` was not
  given to the command that completed the run.

A failure changes nothing in the run: it stays passed, and `delivery pr-create`
can be run; `next_action` in the report gives the command with the options it
needs. Without `--create-pr`, nothing is published.

**Revoke the choice** by deleting `codekb/state/.git/runs/RUN_ID/pr-opt-in.json`
in the main worktree. The run and its results are not affected.

The choice is signed with the runtime key outside the repository
(`runtime-auth.key`), so a file written by hand, or copied from another run or
repository, is refused. Whoever sets `FACTORY_AUTH_DIR` (or `HOME` or
`XDG_CONFIG_HOME`) for the command chooses the signing key, so this refusal does
not hold against them. This is not authentication: any process that runs as you
can read that key, or drive a pseudo-terminal to answer the confirmation. Other
Factory approvals are plain records in the run history with the same limit.

### Follow up the pull request

```sh
factory delivery pr-status --repo . --run RUN_ID [--wait [--timeout SECONDS]]
```

`pr-create` and `--create-pr` print this command as `status_command`. It needs
the pull request record of the run, and `origin` must still be that repository.
It only reads: `gh` GET requests (pull request, base branch, check runs,
statuses, check suites, Actions runs and reviews) and one GraphQL query for
review threads. It
does not push, rerun, comment, resolve or merge, and changes nothing in the run.
Bring a finding back as an Issue or a new run.

The output is JSON. The exit status is `0` for every verdict; only a refusal or
a failed request is an error. `verdict` is the first of these that applies:

| `verdict` | Meaning |
| --- | --- |
| `evidence_no_longer_applies` | The head commit or branch, or the base, is not what the run verified. `evidence.changes` says which. While the pull request is open, a base tip that moved counts too |
| `merged`, `closed` | The pull request is no longer open |
| `checks_failed` | A check run, status, check suite or Actions run of the head commit failed, even if a later attempt passed |
| `changes_requested` | A reviewer's latest decision requests changes |
| `checks_pending` | One of them has not finished, including an Actions run whose later jobs have no check run yet |
| `unknown` | Something could not be read completely, or the pull request or base changed while it was read |
| `no_checks` | GitHub lists nothing for the head commit |
| `unresolved_threads` | A review thread is not resolved |
| `apps_without_checks` | An app opened a check suite and reported nothing in it (see below) |
| `no_successful_checks` | Every check was skipped or neutral |
| `checks_passed` | None of the above. At least one check succeeded |

GitHub opens a check suite for every app that may write checks, and one that
never reports stays queued. Factory cannot tell it from an app that has not
started yet, so it does not wait for an unfinished third-party suite with no
check run and does not report success: `checks.apps_without_checks` names the
apps. Look at them on the pull request. An unfinished `github-actions` suite
counts as pending. Earlier attempts of a re-run workflow are read too (up to 10;
beyond that the result is incomplete).

No verdict is a decision to merge. Required checks and branch protection are not
read (`required_checks` is `unknown`), and a check that GitHub has not yet
registered is not seen. Each check names its issuer (the app, or the account of a
commit status), so a pass from one issuer does not replace another's. Reviews
and threads appear as counts and logins only; comment and review text is never
printed. Names from GitHub lose control characters, are cut to 120 characters,
and are replaced with `(redacted)` if they match a secret pattern.

`--wait` polls, from 10 seconds up to 60 seconds apart, while the pull request
is open, the evidence applies, and a check is pending or none is listed. When
the only thing listed is such a silent suite (common just after a push, before
real checks are registered), it keeps polling until 180 seconds have passed
since it started, then reports `apps_without_checks`. Once any check is listed,
silent suites are not waited for, so a check that is registered later than that
is not seen. It polls for at most
`--timeout` seconds (default 1800, maximum 21600). The first report is
always completed and a request in progress may take up to 60 seconds more.
`wait.timed_out` says whether it gave up. Up to three failed polls in a row are
retried, including one in which only the check suites, Actions runs or earlier
attempts could not be read; after that the last report is printed with
`wait.error`.

A record without its base (`pr_record_outdated`) is completed by running
`delivery pr-create` again while the pull request is open, with `--base` if the
base is not the default branch.

## Local provider contract

The local fake adapter records a ready or stopped lifecycle in the run
directory. It requires the current approved receipt identity and an expiry
within 24 hours. Explicitly require and approve the `verify` stage first:

```sh
factory approval require --repo . --run RUN_ID --stage verify
factory approval approve --repo . --run RUN_ID --stage verify
factory delivery provider start --repo . --run RUN_ID --expires-at UNIX_TIME
factory delivery provider validate --repo . --run RUN_ID
factory delivery provider stop --repo . --run RUN_ID
```

Validation rereads the candidate ref, receipt, approval state, expiry, and stop
state. It performs no preview deployment and makes no provider request. This
adapter is contract evidence only; it does not implement a cloud provider.
