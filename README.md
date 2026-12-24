<h1 align="center">dark-factory</h1>

<p align="center">
An AI software factory that turns a GitHub issue into a local review branch and a verification report.
</p>

<p align="center">
<a href="README.md">English</a> •
<a href="README-ja.md">日本語</a>
</p>

## Domain knowledge and issue refinement

Use [the domain workflow](docs/domain-workflow.md) to propose evidence-backed knowledge, approve its digest, and refine requests into dependent issues. The commands work locally and do not create remote issues.

[The CodeKB guide](docs/codekb.md) describes how to generate, review, save and check evidence-backed documents about a repository. Saving them requires your own approval.

## Install and try it

Install Git and Python 3.11 or later on macOS or Linux (on Windows, use WSL; see [platforms](docs/runtime-controls.md#platforms)). Clone the public repository.

```sh
git clone https://github.com/yoshidashingo/dark-factory.git
cd dark-factory
python3 --version
git --version
```

Start with the read-only workflow overview. It prints the stages and gates without accessing an application repository, run state, agents, GitHub, or Docker.

```sh
python3 plugins/factory/bin/factory workflow
```

### Repository knowledge

Approved graph, issue and knowledge metadata is staged in the application
repository for reuse. Factory never commits or pushes it automatically.
Read committed metadata without a local run or private store.

```sh
python3 plugins/factory/bin/factory assets show --repo /path/to/application --term src
python3 plugins/factory/bin/factory assets show --repo /path/to/application --issue-number 123
python3 plugins/factory/bin/factory assets show --repo /path/to/application --system example-service
```

These views are informational and cannot authorize a run. New approvals can
extend the committed catalog in a fresh clone without inheriting authorization.

To use `factory:start` from Claude Code, Codex, or both, register this local checkout with each client you use.

**Codex**

```sh
codex plugin marketplace add "$PWD"
codex plugin add factory@dark-factory
```

**Claude Code**

```sh
claude plugin marketplace add "$PWD" --scope user
claude plugin install factory@dark-factory --scope user --yes
```

Open the application repository you want to change, then choose one natural-language request in the client.

- Run `factory:start` to analyze this application without an Issue and stop after the source graph.
- Run `factory:start` with GitHub Issue `owner/repository#123` and proceed through requirements.
- Run `factory:issue` to attach GitHub Issue `owner/repository#123` to waiting run `RUN_ID` and continue through requirements.

Model-backed stages require your explicit consent to send bounded stage data. Both clients execute them through Codex CLI 0.162.1 by default. To run them with headless Claude Code (`claude -p`) instead, ask for the Claude Code runtime or pass `--agent-runtime claude-code`; Codex is then not needed. See [Runtime controls](docs/runtime-controls.md#agent-runtime).

## Choose a starting point

Use either the plugin prompts above or the CLI commands below. Run CLI commands from the dark-factory clone root and set `--repo` to the application checkout. Replace `RUN_ID` with the `run_id` returned by a command.

### Start without an Issue

`start` analyzes the application and builds its source graph, then stops before requirements.

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application \
  --through graph \
  --allow-model-data
```

### Start from a GitHub Issue

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application \
  --issue "owner/repository#123" \
  --through requirements \
  --allow-model-data
```

Use `owner/repository#123`, the exact URL `https://github.com/owner/repository/issues/123`, or `#123` / `123` for the repository's `origin`.
Live retrieval supports `github.com` only and requires a matching `origin` and authenticated `gh`.
Factory reads the specified Issue and only comments you select.
It does not write to GitHub or deploy to external review environments.
Jira and Backlog cannot be read directly.
Check the target application's Issue visibility before transferring anything.
Copy only shareable requirements and acceptance criteria into a GitHub Issue.
See [Issue intake](docs/issue-intake.md) for details.

Issue triage is read-only.
The assigned agent and an independent reviewer must both decide `adopt` before requirements proceed.
`hold`, `reject`, or a missing or mismatched review stops the run.

### Attach an Issue to a waiting run

Omit `--through` to bind the Issue only. Add `--through requirements --allow-model-data` to continue in that command.

```sh
python3 plugins/factory/bin/factory issue \
  --repo /path/to/application \
  --run RUN_ID \
  --issue "owner/repository#123" \
  --through requirements \
  --allow-model-data
```

### Resolve questions and resume

Factory may ask up to six questions, one at a time, about detected material uncertainties. Each has choices, a recommendation, and its rationale. Minor uncertainties become assumptions, and some ambiguities may not be detected.

After you answer, resume the same run with the same `--through` target and omit `--issue`. See [Clarification and resuming](docs/clarification.md) for the answer and resume commands.

### Stop before implementation

Set `--through spec` to review the specification first. Preview and verification require an operator-authored recipe outside the application repository. Provide it before `spec` to include its checks. Without a recipe, the test mapping is unevaluated. Adding a recipe after the specification requires a new run. See [Runtime controls](docs/runtime-controls.md) for details.

After the specification gate passes, continue the same run through implementation.

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application \
  --run RUN_ID \
  --through implement \
  --allow-model-data
```

Add the same `--recipe /path/to/recipe.json` if one was bound. Implementation produces a proposed diff and risk assessment. `preview` creates the local review branch.

Check a run without resuming it.

```sh
python3 plugins/factory/bin/factory status --repo /path/to/application --run RUN_ID
```

## Requests during a run

`factory:start` creates a run (as does `factory:stage` for `analyze` only); `factory:issue` binds an Issue to an existing run. For an existing run, you can also use these plugin requests.
None of them bypass the run's gates. A request may report only a generic error when it stops or fails, so use `factory:status` to see the stop gate and next action, if any.

- Run `factory:status` to show the state of run `RUN_ID`, with its stop gate and next action when present.
- Run `factory:stage` to run only the `spec` stage of run `RUN_ID`.
- Run `factory:graph` to find files and evidence related to `checkout` in the source graph of run `RUN_ID`.
- Run `factory:serve` to open the verified preview of run `RUN_ID` locally.

`status` is read-only; it never resumes or approves a run, and it does not show artifact or Issue bodies.
`stage` runs exactly one stage, and the CLI enforces stage order and independent review.
To rerun a stage whose previous attempt was `BLOCK` after changing its artifact, pass a reason code with `--retry-reason`.
`graph` returns only committed files as evidence, and can also export the reviewed graph as JSON.
`serve` requires an approved recipe and starts a read-only, loopback-only preview.
For CLI examples, see [Runtime controls](docs/runtime-controls.md).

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

| Stages | What you get |
| --- | --- |
| Analyze and source graph | Definitions, references, and dependencies traced from a pinned commit |
| Requirements | Requirements and acceptance criteria, with one recommended question at a time when a material decision is needed |
| Specification | A mapping from requirements and acceptance criteria to tests |
| Implementation | A proposed diff and change-risk assessment |
| Preview | A local review branch and Docker preview using the operator recipe |
| Verification | Test results using the same recipe |
| Report | Run state, review decisions, and check results |

An independent reviewer evaluates each stage output, and the required checks run before the next stage. Human approval stays explicit where a gate requires it: stage approvals (`approval approve`), issue HOLD releases, clarification answers and saving domain knowledge ask for a one-time code on the person's own interactive terminal, so a model-driven client running them cannot complete them. This is a procedural control, not authentication: a process that deliberately drives a pseudo-terminal could still answer it (see [runtime controls](docs/runtime-controls.md)). High or unknown risk requires two independent reviews and rollback approval; changes to tests, test and check configuration, recognized CI configuration and agent instruction files such as `SKILL.md` are treated as high risk ([list](docs/change-risk.md)). After a review BLOCK, the next reviewer must clear each earlier finding by ID before a retry can pass. Medium, high, and unknown-risk changes require a mapping from affected files to acceptance tests.

Reviews and checks can miss problems. Have a person confirm expected behavior against real-world examples.

## Read status and next steps

`status.acceptance_mapping` contains the requirement-to-test mapping and its plan binding. When `plan_status` is `bound`, specification and verification use the same plan. `plan_sha256` identifies the plan derived from requirements, acceptance criteria, and test IDs.

| Mapping status | Meaning and next step |
| --- | --- |
| `approved` | The mapping is approved. |
| `proposed` | Specification was blocked. Resolve its findings and reevaluate this unapproved proposal. |
| `unevaluated` | The requirement-to-test mapping has not been evaluated. |
| `unavailable` | Read `status.acceptance_mapping.reason`. Follow `stop_gate.next_action` only when present. |

If `stop_gate` appears, `reason` explains why the run stopped. Follow `next_action` only when present. A status check never resumes a run or grants approval.

## Local issue queue

Add pinned issues with `factory queue add`, inspect them with `factory queue list`, and run a bounded batch with `factory queue run --allow-model-data`. Model data consent and normal human approvals remain required. Stopped runs are held for inspection and independent entries can continue. See the [queue guide](docs/issue-intake.md#automatic-dispatch).

## Runtime requirements

| Operation | Requirement |
| --- | --- |
| Model-backed stages | Codex CLI 0.162.1 (default), or Claude Code 2.1.351 or later 2.x with `--agent-runtime claude-code` |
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
| [Acceptance evidence](docs/acceptance-evidence.md) | [Traceability queries](docs/traceability.md) | [Run review and improvements](docs/run-review.md) |
| [CodeKB](docs/codekb.md) | [Entry points](docs/entry-points.md) | [Compatibility results](docs/compatibility.md) |
