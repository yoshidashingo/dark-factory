<h1 align="center">AI Dark Factory</h1>

<p align="center">
An AI software factory that turns a GitHub issue into a local review branch and a verification report.
</p>

<p align="center">
<a href="README.md">English</a> •
<a href="README-ja.md">日本語</a>
</p>

<p align="center">
<a href="#ways-to-start-a-request">Ways to start</a> •
<a href="#quick-start">Quick start</a> •
<a href="#from-an-issue-to-a-report">Issue to report</a> •
<a href="#when-a-run-stops">When a run stops</a> •
<a href="#safety-and-approvals">Safety</a> •
<a href="#where-the-code-is">Code</a> •
<a href="#guides">Guides</a>
</p>

AI Dark Factory takes an Issue through requirements, a specification, code and tests, and stops whenever a check, an independent AI reviewer or a person has not approved the current step. Use it when you want AI to propose a change but need to see the evidence before you accept it. Run it from the command line, Claude Code or Codex.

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

- **You get** a local branch named `factory/<RUN_ID>` and a `report.md` with the review decisions and check results.
- **It does not** push, open pull requests, deploy or write to GitHub. It cannot start from an existing pull request or branch ([entry points](docs/entry-points.md)).
- **You still decide.** Reviews and checks can miss problems. Have a person confirm the behavior against real-world examples.

Three terms appear throughout. A **run** is one pass through these stages, pinned to one commit. A **gate** is a condition that must pass before the next stage. A **recipe** is a JSON file you write that says how to preview and test your application in Docker.

## Ways to start a request

| What you want | How to start |
| --- | --- |
| Look into an application without an Issue | `start` (`factory:start`). It stops after analysis and the source graph. |
| Make a change from a GitHub Issue | `start --issue`. To attach an Issue to an existing run, use `issue` (`factory:issue`). |
| Try it without filing an Issue | Pass `--issue owner/repo#number` together with the request as JSON in `--issue-fixture`. |
| Split a large request | `factory:issue-refine` proposes small Issues. File them, then `queue` processes them in order. |

It cannot start from an existing pull request or branch, or read Jira or Backlog ([entry points](docs/entry-points.md), in Japanese).

If you already built a prototype, start with the [adoption guide](docs/prototype-to-production/README.md) (in Japanese).

## Before you start

| To do this | You need |
| --- | --- |
| Look around | Git and Python 3.11 or later |
| Analyze an application | One signed-in model CLI: Codex CLI 0.179.0 (default), or Claude Code 2.1.351 or later 2.x |
| Read a GitHub Issue | `gh`, signed in, and an application whose `origin` is the Issue's `github.com` repository |
| Preview, verify and serve | A local Docker Engine, a recipe, and the image it names already on your computer |

The application must be a Git repository with at least one commit. Analysis stops if a committed file looks like a credential ([what to do](docs/runtime-controls.md#files-that-stop-source-analysis)).

Factory runs on macOS and Linux, and on Windows through WSL. Version 0.15.0 was tested only on Linux. Test results for 0.16.0, 0.17.0, 0.17.1 and 0.17.2 are not recorded here yet ([results](docs/compatibility.md), [platforms](docs/runtime-controls.md#platforms)).

## Quick start

Clone the repository, show the stages and check your tools. These commands send nothing to a model.

```sh
git clone https://github.com/yoshidashingo/dark-factory.git
cd dark-factory
python3 plugins/factory/bin/factory workflow
python3 scripts/factory_doctor.py --json
```

Next, analyze an application. Run every command in this README from the dark-factory clone, and point `--repo` at the application.

> **`--allow-model-data` is your consent to send data to a model.** The data can include committed source code, Issue text and your answers to questions. It goes through Codex CLI by default. To use Claude Code instead, add `--agent-runtime claude-code` to every command that has `--allow-model-data`. Do not use Claude Code where your organization manages its hooks, because a hook can receive the data. See [agent runtime](docs/runtime-controls.md#agent-runtime).

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application --through graph --allow-model-data
```

This builds a graph of definitions, references and dependencies, then stops. It also stages `codekb/graphs/graph.json` in the application repository. Search the graph with the `run_id` from the output.

```sh
python3 plugins/factory/bin/factory graph query \
  --repo /path/to/application --run RUN_ID checkout
```

## From an Issue to a report

| Step | What you do | What you get |
| --- | --- | --- |
| 1 | Write a recipe | A JSON file that says how to preview and test |
| 2 | Create the specification | Reviewed requirements and specification |
| 3 | Implement | A proposed diff and a risk assessment |
| 4 | Approve a high-risk change (only if asked) | A person's rollback approval |
| 5 | Preview, verify and report | The review branch and the report |
| 6 | Look at the result | Your decision to accept it or not |

### 1. Write a recipe

Keep it outside the application repository. It needs `static`, `acceptance` and `red_team` checks. Adapt `examples/cli-preview-recipe.json`, which tests dark-factory itself.

For any change beyond ordinary documentation, the `acceptance` checks must also list every affected file in `regression_paths`, as exact paths without wildcards. Affected files include those that depend on the changed code. If one is missing, the run stops before preview and you need a new run with a corrected recipe; the recipe check below does not detect this. See [acceptance checks and affected files](docs/change-risk.md).

```sh
python3 scripts/factory_recipe_check.py \
  --repo /path/to/application --recipe /path/to/recipe.json
```

### 2. Create the specification

Pass the recipe now: a run whose specification passed without one cannot reach preview.

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application --issue "owner/repository#123" \
  --recipe /path/to/recipe.json --through spec --allow-model-data
```

To continue the run from the quick start, use `issue --run RUN_ID` in place of `start`. You can also give the Issue as its exact URL, or as `#123` for the repository in `origin`.

An agent and an independent reviewer must both decide `adopt`; otherwise the run stops. Factory reads only that Issue and the comments you select. It cannot read Jira or Backlog. Before you copy anything into an Issue, check who can see it, and copy only what may be shared. See [Issue intake](docs/issue-intake.md).

### 3. Implement

Read the specification result, then continue the same run without `--issue`. This produces a proposed diff and a risk assessment.

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application --run RUN_ID \
  --recipe /path/to/recipe.json --through implement --allow-model-data
```

### 4. Approve a high-risk change

Skip this step unless `status` reports that rollback approval is required. A person runs it in their own terminal and types the code shown there. See [change risk](docs/change-risk.md) for what the plan must say. If it reports only `recipe_required`, go to step 5, which supplies the recipe.

```sh
cat /path/to/rollback-plan.txt | python3 plugins/factory/bin/factory approval approve \
  --repo /path/to/application --run RUN_ID --stage implement \
  --recipe /path/to/recipe.json --rollback-plan -
```

### 5. Preview, verify and report

This creates the review branch, runs the recipe's checks in Docker and writes the report.

```sh
python3 plugins/factory/bin/factory start \
  --repo /path/to/application --run RUN_ID \
  --recipe /path/to/recipe.json --through report --allow-model-data
```

### 6. Look at the result

`status` prints the location of the report as `report_path`. `serve` opens the preview on your computer only and stops after one hour by default.

```sh
python3 plugins/factory/bin/factory status --repo /path/to/application --run RUN_ID
git -C /path/to/application show factory/RUN_ID
python3 plugins/factory/bin/factory serve \
  --repo /path/to/application --run RUN_ID --recipe /path/to/recipe.json
```

To change a result that has already passed review, edit the Issue and start a new run.

## Use it from Claude Code or Codex

Register the GitHub repository with the client you use. Later versions then install with the update commands. This follows the `main` branch, so you can get changes newer than the latest release.

**Claude Code**

Install:

```sh
claude plugin marketplace add https://github.com/yoshidashingo/dark-factory.git --scope user
claude plugin install factory@dark-factory --scope user --yes
```

Update:

```sh
claude plugin marketplace update dark-factory
claude plugin update factory@dark-factory --scope user
```

Claude Code's update command replaces the plugin only when its version number changes. To get newer changes from `main` under the same version number, run `claude plugin marketplace update dark-factory` first, then `claude plugin uninstall factory@dark-factory --scope user`, then the `claude plugin install` command again.

**Codex**

Install:

```sh
codex plugin marketplace add https://github.com/yoshidashingo/dark-factory.git
codex plugin add factory@dark-factory
```

Update:

```sh
codex plugin marketplace upgrade dark-factory
codex plugin add factory@dark-factory
```

Restart running sessions after installing or updating.

**Switching from a local folder:** first remove the old registration with `claude plugin marketplace remove dark-factory` (this also uninstalls the plugin) or `codex plugin marketplace remove dark-factory`, then run the install commands.

**Local clone or extracted release ZIP:** you can instead run the install commands from that folder with `"$PWD"` in place of the URL. Use the ZIP for your client (`-claude-code.zip` or `-codex.zip`). Update the folder first (`git pull`, or replace its contents with the newer ZIP's), then run the update commands. For Codex, run only `codex plugin add factory@dark-factory`.

Open the application repository and ask in plain language. Both clients run the stages through Codex CLI unless you ask for the Claude Code runtime.

<details>
<summary>Skills and example requests</summary>

| Skill | Example request |
| --- | --- |
| `factory:start` | Analyze this application without an Issue and stop after the source graph. |
| `factory:issue` | Attach `owner/repository#123` to run `RUN_ID` and continue through requirements. |
| `factory:status` | Show why run `RUN_ID` stopped and what to do next. |
| `factory:stage` | Run only the `spec` stage of run `RUN_ID`. |
| `factory:graph` | Find files related to `checkout` in run `RUN_ID`. |
| `factory:serve` | Open the verified preview of run `RUN_ID`. |
| `factory:issue-refine` | Split this request into small, dependent Issue proposals. |
| `factory:knowledge-update` | Propose domain knowledge from this document. |

</details>

## When a run stops

Start with `status`. `stop_gate.reason` says why the run stopped. When there is a `next_action`, in `stop_gate` or at the top level of the output, follow it over the table below. `status` only reads; it never resumes or approves a run.

| Situation | What to do |
| --- | --- |
| **A review answer could not be read in full** (`guidance_code` is `review_unread`) | Do not retry or use `issue-release`; leave the run stopped. The verdict may have been `BLOCK`. A new run takes over neither that verdict nor any open finding, so it is not a safe recovery ([details](docs/runtime-controls.md#retry-reviews)). |
| **A question is waiting** | A person answers in their own terminal, then you resume the same run with its original scope (below). |
| **A review returned `BLOCK`** | Fix the cause, then check the conditions below before rerunning that stage. |
| **The Issue was put on `hold`** | A person releases it with `issue-release`, then requests a new decision. The release alone does not continue the run ([Issue intake](docs/issue-intake.md)). |
| **The application changed** | A run stays on its original commit. Start a new run to use a newer one. |

### Answer a question and resume

- Read the question with `clarify show` and answer with `clarify answer` ([clarification](docs/clarification.md)).
- If you had run only `stage requirements`, rerun only that stage in the same run.
- Otherwise use `start --run RUN_ID` with the original `--through`, or without it if you gave none. Do not give `--issue` again.
- Keep the original `--recipe`, `--self-host-grant` and `--agent-runtime`. Add `--allow-model-data` only if your existing consent covers this same operation.
- Factory asks up to six questions per run, one at a time, each with choices and a recommendation. It records minor uncertainties as assumptions and may miss some ambiguities.

### Rerun a stage after a `BLOCK`

`--retry-reason` belongs to `stage`, not to `start`.

```sh
python3 plugins/factory/bin/factory stage STAGE \
  --repo /path/to/application --run RUN_ID \
  --retry-reason review_feedback_applied --allow-model-data
```

- Also give the original options, such as the recipe.
- The reason is a fixed value. In `status`, find the last `blocked` entry in `stages.STAGE.history`. If `feedback_ids` or `failed_check_ids` names an ID, use `review_feedback_applied`; if neither does, use `independent_evidence_added`.
- If the artifact is still the same as a blocked one, the run stops without another review. A missing or unsuitable reason also stops it.
- A stage has three attempts per run, and a stop like the ones above still uses one.
- The report is built from the saved run, so it normally does not change. Read the [retry conditions](docs/runtime-controls.md#timeouts-attempts-and-progress) before rerunning it.
- The next reviewer must resolve the earlier `BLOCK` and clear every finding recorded with an ID; [some findings are recorded without one](docs/runtime-controls.md#retry-reviews).

<details>
<summary>How to read <code>status.acceptance_mapping</code></summary>

It shows which tests cover each requirement.

| State | Meaning |
| --- | --- |
| `approved` | Approved |
| `proposed` | The specification was blocked, so this is not approved |
| `unevaluated` | Not evaluated, for example because there is no recipe |
| `unavailable` | Cannot be shown; see its `reason` |

</details>

## Safety and approvals

- **Independent review.** A separate reviewer evaluates every stage, and the required checks run before the next stage.
- **Human approval.** Actions such as stage approval, `hold` release, answers and saving knowledge require a one-time code typed in a person's own terminal. This is a procedural control, not authentication: a process that drives a pseudo-terminal could answer it. Do not let an agent run these commands.
- **Risk.** Medium risk and above requires acceptance tests mapped to every affected file. High risk also requires two independent reviews and rollback approval. It includes changes to payments, authentication, databases, tests, check or CI configuration and agent instructions. `unknown` risk stops before preview, and approval cannot waive it. Detection is heuristic, so a lower rating does not mean a change is safe ([change risk](docs/change-risk.md)).
- **Model tools.** With Codex, Factory confirms that prohibited tools are disabled before it sends data. With Claude Code, it requests a session without tools and rejects the response if one was used.
- **Credentials.** The credential check knows only common forms. It is not a complete secret scan.
- **Docker.** Previews run without network access, as a non-root user, on a read-only copy. Factory never pulls images or connects to a remote Docker.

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
python3 plugins/factory/bin/factory assets show --repo /path/to/application --term src
```

If a repository still has the storage of 0.17.0 or earlier (`.dark-factory/` and `dark-factory/` in the Git directory), run `factory storage migrate --repo /path/to/application` once. `git clean -fdx` deletes the private records. See [compatibility](docs/compatibility.md#保存先の統合0171).

## More features

- [Domain knowledge](docs/domain-workflow.md): save evidence-backed terms and rules, and refine a request into dependent Issue proposals. It creates nothing on GitHub.
- [CodeKB](docs/codekb.md): generate, review and save documents that explain a repository, and check whether they are current.
- [Local queue](docs/issue-intake.md#automatic-dispatch): process several Issues in dependency order. A stopped run is held for inspection while independent entries continue. Model-data consent and human approvals still apply.

## Where the code is

| Path | Contents |
| --- | --- |
| [`plugins/factory/factory/`](plugins/factory/factory) | The Python package that does the work |
| [`plugins/factory/bin/factory`](plugins/factory/bin/factory) | Command-line entry point |
| [`plugins/factory/skills/`](plugins/factory/skills) | Skills for Claude Code and Codex |
| [`scripts/`](scripts) | Helper tools, such as the doctor, the recipe check and the packager |
| [`tests/`](tests) | Tests |
| [`formal/`](formal) | Lean models and proofs |
| [`examples/`](examples) | Example recipes |
| [`docs/`](docs) | Guides |

To start reading the code, pick a file in `plugins/factory/factory/`.

| You want to know about | File |
| --- | --- |
| Commands and options | [`cli.py`](plugins/factory/factory/cli.py) |
| How stages and gates advance | [`workflow.py`](plugins/factory/factory/workflow.py) |
| How run state is saved | [`state.py`](plugins/factory/factory/state.py) |
| Model calls | [`agents.py`](plugins/factory/factory/agents.py) |
| Reading sources and the graph | [`sources.py`](plugins/factory/factory/sources.py), [`knowledge.py`](plugins/factory/factory/knowledge.py) |
| Change risk | [`risk.py`](plugins/factory/factory/risk.py) |
| Creating the review branch | [`branch.py`](plugins/factory/factory/branch.py) |
| Docker previews | [`preview.py`](plugins/factory/factory/preview.py) |

## Guides

Most guides are in Japanese. **(EN)** marks those in English.

### First steps

| Guide | What it covers |
| --- | --- |
| [Entry points](docs/entry-points.md) | Where each kind of request starts, and what is out of scope |
| [Adoption guide](docs/prototype-to-production/README.md) | Bringing AI Dark Factory to an app you prototyped |

### Planning and intake

| Guide | What it covers |
| --- | --- |
| [Source graph and tools](docs/source-tools.md) (EN) | Reading a pinned commit, reviewing impact, recording knowledge |
| [Issue intake](docs/issue-intake.md) (EN) | Adopt, hold or reject, and the local queue |
| [Clarification and resuming](docs/clarification.md) | Answering questions and resuming |
| [Business rules](docs/business-rules.md) | Approving and checking typed business rules |
| [Evidence prefetch](docs/evidence-learning.md) (EN) | Learning which file to give the analyze reviewer first |
| [CodeKB](docs/codekb.md) | Documents that explain a repository |

### Operation and delivery

| Guide | What it covers |
| --- | --- |
| [Operator commands](docs/operator-tools.md) | Doctor, run list and metrics |
| [Runtime controls](docs/runtime-controls.md) (EN) | Timeouts, retries, agent runtime and preview |
| [Change risk and gates](docs/change-risk.md) | Risk levels and extra conditions |
| [Acceptance evidence](docs/acceptance-evidence.md) | Evidence per condition, and results fixed in advance |
| [Delivery records](docs/delivery.md) (EN) | Verification receipts and an offline Draft PR plan |
| [Run review and improvements](docs/run-review.md) | Recording human operations and looking back |
| [Traceability queries](docs/traceability.md) | Following requirements, knowledge and code |
| [Self-host operations](docs/self-hosting.md) | Making changes to dark-factory with itself |
| [Self-host migration](docs/self-host-migration.md) | Verifying and promoting a self-host candidate |

### Verification and release

| Guide | What it covers |
| --- | --- |
| [Verification scope](docs/verification.md) | Verification records of earlier versions |
| [Local CI contract](docs/local-ci-contract.md) | Reproducing the same checks locally |
| [Evaluation corpus](docs/evaluation.md) | Evaluation with fixed small changes |
| [Lean model boundary](docs/lean.md) | What is formalized (needs Lean 4.31.0) |
| [Issue implementation coverage](docs/issue-coverage.md) | Index of files and tests per Issue |
| [Compatibility results](docs/compatibility.md) | Where install and update were checked |
| [Packaging](docs/packaging.md) (EN) | Building the distribution ZIPs |
| [Release versioning](docs/release-versioning.md) (EN) | Version numbers and provenance |
