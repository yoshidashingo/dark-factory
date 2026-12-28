# Local delivery evidence

Factory can export a portable verification receipt, prepare an offline Draft PR
plan, and exercise the provider input contract with a local adapter. These
commands read local Git and run state only; they do not contact GitHub or
another provider.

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
