<h1 align="center">dark-factory</h1>

<p align="center">
An AI software factory that turns a GitHub issue into a local review branch and a verification report.
</p>

<p align="center">
<a href="README.md">English</a> •
<a href="README-ja.md">日本語</a>
</p>

## Workflow

```mermaid
flowchart TB
  subgraph plan[Plan]
    direction LR
    A[Analyze] --> G[Graph] -->|Issue adopted| R[Requirements] --> S[Spec]
  end
  subgraph delivery[Build and verify]
    direction LR
    I[Implement] --> P[Preview] --> V[Verify] --> O[Report]
  end
  plan --> delivery
  style plan fill:#eff6ff,stroke:#93c5fd,color:#172554
  style delivery fill:#f0fdfa,stroke:#5eead4,color:#134e4a
  classDef planning fill:#1e3a8a,stroke:#1e40af,color:#fff
  classDef build fill:#115e59,stroke:#0f766e,color:#fff
  class A,G,R,S planning
  class I,P,V,O build
  linkStyle default stroke:#64748b
```

An Issue run proceeds to requirements only when both the assigned agent and an independent reviewer decide to adopt it. Without an Issue, `start` runs `analyze` and `graph`, then stops before requirements.

| Stages | What you get |
| --- | --- |
| Analyze and source graph | Definitions, references, and dependencies traced from a pinned commit |
| Requirements | Requirements and acceptance criteria. When a decision is needed, Factory asks one question at a time with evidence and a recommendation |
| Specification | A mapping from requirements and acceptance criteria to tests |
| Implementation | A local review branch, diff, and change-risk assessment |
| Preview and verification | Docker preview and test results using the same recipe |
| Report | Run state, review decisions, and check results |

An independent reviewer evaluates each stage output, and the required checks run before the next stage. Human approval stays explicit where a gate requires it. High or unknown risk requires two independent reviews and rollback approval. Medium, high, and unknown-risk changes require a mapping from affected files to acceptance tests.

## Try it locally

Run these commands from the dark-factory repository root. The Factory CLI requires Python 3.11 or later and Git.

Inspect the built-in workflow first. This read-only command prints the stage order and gates without accessing the target repository, run state, agents, GitHub, or Docker.

```sh
python3 plugins/factory/bin/factory workflow
```

Starting a model-backed run requires explicit consent to send bounded stage data. The example reads an Issue and stops after requirements.

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application \
  --issue "owner/repository#123" \
  --through requirements \
  --allow-model-data
```

Factory reads the specified Issue and only the comments you select. It does not create GitHub pull requests, update Issues, or deploy to external review environments. Live Issue reads need authenticated `gh`. Offline runs can use local fixtures.

Check a run without resuming it.

```sh
python3 plugins/factory/bin/factory status --repo /path/to/application --run RUN_ID
```

### Read status and next steps

`status.acceptance_mapping` contains the requirement-to-test mapping and its plan binding. When `plan_status` is `bound`, specification and verification use the same plan. `plan_sha256` identifies the plan derived from requirements, acceptance criteria, and test IDs.

| Mapping status | Meaning and next step |
| --- | --- |
| `approved` | The mapping is approved. |
| `proposed` | Specification was blocked. Resolve its findings and reevaluate this unapproved proposal. |
| `unevaluated` | The requirement-to-test mapping has not been evaluated. |
| `unavailable` | Read `status.acceptance_mapping.reason`. Follow `stop_gate.next_action` only when present. |

If `stop_gate` appears, `reason` explains why the run stopped. Follow `next_action` only when present. A status check never resumes a run or grants approval.

## Plugins

Choose one client and register this checkout or an extracted package as its marketplace.

### Codex

```sh
codex plugin marketplace add /path/to/dark-factory
codex plugin add factory@dark-factory
```

### Claude Code

```sh
claude plugin marketplace add /path/to/dark-factory --scope user
claude plugin install factory@dark-factory --scope user --yes
```

## Runtime requirements

| Operation | Requirement |
| --- | --- |
| Model-backed stages | Codex CLI 0.162.1 for both plugins |
| Live GitHub Issues | Authenticated `gh` for read-only Issue and comment access |
| Preview, verify, or serve | Local Docker Engine and an existing immutable image named by the recipe |
| Formal checks | Lean 4.31.0 |
| Claude Code plugin install or smoke check | Claude Code CLI |

Factory verifies that prohibited tools are disabled before model requests. Use `--allow-model-data` only after explicit user consent. Factory records model names and reasoning effort only when the provider returns them.

Keep operator recipes outside the application repository. Use the same recipe for preview, verify, and serve. Docker preview uses a read-only snapshot, no network, and a non-root user. Factory does not pull images or connect to remote Docker.

## Guides

| Planning and intake | Operation and delivery | Verification and release |
| --- | --- | --- |
| [Source graph and tools](docs/source-tools.md) | [Operator commands](docs/operator-tools.md) | [Evaluation corpus](docs/evaluation.md) |
| [Issue intake](docs/issue-intake.md) | [Runtime controls](docs/runtime-controls.md) | [Issue implementation coverage](docs/issue-coverage.md) |
| [Clarification and resuming](docs/clarification.md) | [Self-host operations](docs/self-hosting.md) | [Verification scope](docs/verification.md) |
| [Business rules](docs/business-rules.md) | [Self-host migration](docs/self-host-migration.md) | [Lean model boundary](docs/lean.md) |
| [Evidence prefetch](docs/evidence-learning.md) | [Delivery records](docs/delivery.md) | [Packaging](docs/packaging.md) |
| [Change risk and gates](docs/change-risk.md) | [Local CI contract](docs/local-ci-contract.md) | [Release versioning](docs/release-versioning.md) |
