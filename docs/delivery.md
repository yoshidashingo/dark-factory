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
factory approval approve --repo . --run RUN_ID --stage implement --rollback-plan -
```

The `-` value reads bounded plan text from standard input. A version 1 receipt
remains readable for its own schema and digest, but cannot verify or serve as
proof for a current run; current-run verification requires a version 2 receipt
bound to the current risk assessment and regression evidence.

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
