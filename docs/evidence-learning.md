# Evidence prefetch learning

The analyze reviewer can receive one learned whole file before its first
review. This is a private, operator-approved policy. No policy is enabled by
default, and this change does not create one in user storage.

## How eligibility is established

The offline proposer reads runs through `Store.load`; it does not use status
summaries, documentation examples, or model-generated training records. A
positive must be a valid, passed analyze run with an `evidence_retry` audit:

- The initial independent reviewer returned `BLOCK / insufficient_context`.
- A distinct follow-up reviewer returned `PASS`, and the deterministic checks
  passed.
- The complete saved retry audit is present in both the review and evidence
  ledger. The catalog is reconstructed from the pinned artifact and revision;
  issued IDs must match exactly, requested IDs must be issued, and included IDs
  must match a reconstruction of the whole-file retry context.
- The issue was read through the GitHub read-only path, its repository slug
  matches the local GitHub `origin`, and the run has no self-host scope.

At least four distinct pinned positive inputs and two ordinary successful
control inputs are required. The proposer uses only the training positives to
choose a single path and up to three hashed issue-title terms. At least two
positives are held out; they must match the frozen rule and show that the file
would be added from the original audit. Controls are replayed independently;
they must not match, and their source context must remain identical. Repeated
runs of the same pinned issue and revision count once.

The live workflow reads only a private active policy whose content digest is
approved by a different operator. Before approval, the CLI re-reads validated
runs from the recorded local repository path and repeats the deterministic
replay. It checks the exact policy, origin, input identity sets, replay counts,
and schema against the private proposal; stale or altered proposals are
rejected. The proposal includes the candidate repository path and GitHub origin
so an operator can inspect its provenance.

The proposer and approver strings are operator-declared labels. The CLI does
not authenticate those identities or prove they belong to different people;
separate labels are a procedural control for the operator to enforce.

At runtime the policy can select only a path
already present in the current pinned evidence catalog. The workflow rereads
that complete blob from the pinned revision and applies it only when it can
keep every existing full file unchanged, stay within the existing file and
serialized-byte limits, and preserve metadata for any displaced omission. A
missing, invalid, disabled, stale, ambiguous, or non-fitting policy leaves the
normal reviewer input unchanged. Scoped self-host runs are not eligible.

Each applied prefetch adds a bounded audit to the review digest and run evidence
chain. It contains the policy and catalog versions, policy digest, run and
attempt identity, pinned revision, original/current evidence IDs and
path/blob/size metadata, and IDs for metadata-only omissions displaced to make
room. It contains no source contents or issue title. The audit is retained when
the first reviewer returns PASS or when an ordinary `insufficient_context`
retry follows; prefetched runs are excluded from later training and controls.

Disabling leaves a private disabled record and appends a bounded operator
history event. A later rollout requires a new proposal and a new independent
approval; an approved proposal is removed after activation and cannot be
replayed by itself.

## Operator commands

Run from the repository with its package directory on `PYTHONPATH`:

```sh
PYTHONPATH=plugins/factory python3 -m factory.evidence_learning status
PYTHONPATH=plugins/factory python3 -m factory.evidence_learning propose \
  --repo /path/to/repository --proposer 'Operator One'
PYTHONPATH=plugins/factory python3 -m factory.evidence_learning approve \
  --repo /path/to/repository --repository owner/name \
  --approver 'Operator Two' --policy-sha256 <digest-from-propose>
PYTHONPATH=plugins/factory python3 -m factory.evidence_learning disable \
  --repo /path/to/repository --operator 'Operator Two' \
  --reason 'The rule needs re-evaluation'
```

`propose` and `approve` accept `--policy-dir /absolute/private/path` for an
alternate operator-controlled directory outside the candidate repository.
On macOS, the default is `~/Library/Application Support/dark-factory/evidence-learning`;
the directory and policy files must be owned by the current user and private.
Proposal and approval are separate commands. Approval requires the exact digest
printed by `propose`, and the proposer cannot approve their own policy. A
proposal alone never changes review input. The labels are declared, not
authenticated, and the approval command reruns the proposal replay against the
current local run store before enabling it.

The command only reads local Git state and validated run databases. It does not
query GitHub or another service. It reports `not_eligible` until the required
independent positives and controls exist. Current test fixtures are temporary
and are never written to the default operator directory.
