<h1 align="center">AI Dark Factory</h1>

<p align="center">
An AI software factory that turns a GitHub issue into a local review branch and a verification report.
</p>

<p align="center">
<a href="README.md">English</a> •
<a href="README-ja.md">日本語</a>
</p>

<p align="center">
<a href="#how-it-works">How it works</a> •
<a href="#ways-to-start-a-request">Ways to start</a> •
<a href="#quick-start">Quick start</a> •
<a href="#code-graph">Code graph</a> •
<a href="#codekb">CodeKB</a> •
<a href="#from-an-issue-to-a-report">Issue to report</a> •
<a href="#when-a-run-stops">When a run stops</a> •
<a href="#safety-and-approvals">Safety</a> •
<a href="#where-the-code-is">Code</a> •
<a href="#guides">Guides</a>
</p>

AI Dark Factory takes an Issue through requirements, a specification, code and tests, and stops whenever a check, an independent AI reviewer or a person has not approved the current step. Use it when you want AI to propose a change but need to see the evidence before you accept it. Run it from the command line, Claude Code, Codex or [OpenCode](#opencode).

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

## How it works

Factory is a Python command that runs on your computer. The Claude Code, Codex and OpenCode skills call the same command.

```mermaid
flowchart LR
  P[You] --> C[factory command]
  S[Claude Code / Codex / OpenCode<br>skills] --> C
  C --> W[Stages and gates]
  W -->|reads a pinned commit| G[(Application Git repository)]
  W -->|writes and reviews| M[Model CLI<br>Codex or Claude Code]
  W -->|preview and checks| D[Local Docker]
  W --> K[(codekb/ in the application)]
  H[GitHub Issue] -->|read with gh| C
```

The stages run in this order. All eight need a pass from a reviewer (a model) other than the author, and need `--allow-model-data`.

| Stage | Author | Main input | Result | Extra condition |
| --- | --- | --- | --- | --- |
| `analyze` | Program | The pinned commit | File excerpts and path checks | No file that looks like a credential |
| `graph` | Program | `analyze` result | Source graph | |
| `requirements` | Model | Issue, analysis, graph | Requirements (`REQ-001` and so on), or a question | A bound Issue with an `adopt` decision |
| `spec` | Model | Requirements, the recipe's checks | Specification and acceptance criteria | |
| `implement` | Model | Requirements, spec, source | Proposed edits and a change-risk assessment | The same recipe as for `spec` |
| `preview` | Program | Edits, recipe | Review branch and a start-up check in Docker | A recipe; a person's rollback approval for high risk. `unknown` risk stops here even with approval |
| `verify` | Program | Preview, recipe | Check results | Every configured check passes |
| `report` | Program | The saved run, recipe | `report.md` | The same recipe as for preview; rollback approval for high risk |

`factory workflow` prints the stage definitions.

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
| Look around | Git and Python 3.12 or 3.14 (no other version is supported) |
| Analyze an application | One signed-in model CLI: Codex CLI 0.162.1 (default), or Claude Code 2.1.351 or later 2.x |
| Read a GitHub Issue | `gh`, signed in, and an application whose `origin` is the Issue's `github.com` repository |
| Preview, verify and serve | A local Docker Engine, a recipe, and the image it names already on your computer |

The application must be a Git repository with at least one commit. Analysis stops if a committed file looks like a credential ([what to do](docs/runtime-controls.md#files-that-stop-source-analysis)).

When you specify a recipe, `factory start` checks the committed snapshot before calling a model. `factory issue` runs this check only when you specify a recipe and `--through` specifies `preview` or a later stage. For example, `factory issue --through spec` skips this check.

The snapshot can contain at most **2,000 files and 16 MiB in total**. Each tracked path counts, even when several paths share the same content. The [recipe check](docs/operator-tools.md) measures the current commit and ignores uncommitted changes. [Resuming a run](docs/runtime-controls.md#preview-snapshot-capacity) uses its saved commit.

Factory runs on macOS and Linux, and on Windows through WSL. Version 0.15.0 was tested only on Linux. Test results for 0.16.0, 0.17.0, 0.17.1, 0.17.2 and 0.17.4 are not recorded here yet ([results](docs/compatibility.md), [platforms](docs/runtime-controls.md#platforms)).

## Quick start

Clone the repository, show the stages and check your tools. These commands send nothing to a model.

Run `scripts/factory_doctor.py` and `scripts/factory_recipe_check.py` from the root of the checkout or any of the three extracted 0.17.4 ZIPs. ZIPs also carry copies under `plugins/factory/scripts/` for use after installation. With a direct marketplace install from Git, use the source checkout for these tools.

The doctor probes the Docker CLI and may contact a local daemon. Run it only in a dedicated environment. Skip it on a shared Mac.

```sh
git clone https://github.com/yoshidashingo/dark-factory.git
cd dark-factory
python3 plugins/factory/bin/factory workflow
# Dedicated environment only
python3 -I -S -B scripts/factory_doctor.py --json
```

Next, analyze an application. Run the following commands from the dark-factory clone, and point `--repo` at the application.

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

## Code graph

A program builds the source graph by reading the files of a pinned commit statically. Building it uses no model (`start --through graph` uses one to review the result). It never runs the application's code.

```mermaid
flowchart LR
  T[Files in<br>the commit] --> A[Filter and excerpt<br>analyze] --> F[File nodes and<br>dependency edges] --> J[(graph.json)]
  A --> Y[Python definitions<br>and references] --> J
```

| Element | Meaning |
| --- | --- |
| Node | A file. Python files also carry definitions and references |
| Edge `imports` | A Python `import` |
| Edge `tests` | An `import` from a test |
| Edge `documents` | A Markdown link or wiki link |
| Edge `python_reference` | A Python reference matched to a definition (static inference) |

Each edge records the commit, file and line.

**Limits**

- Code in other languages appears as file nodes only, with no dependency edges ([#134](https://github.com/yoshidashingo/dark-factory/issues/134)).
- Python definitions and references come only from files of 4,000 characters or fewer. `import` lines are read from larger files too.
- The limits are 2,000 files, 1 MiB per file, 16 MiB in total and 20,000 edges. Binary files and files that look like secrets are left out.
- Dynamic calls are not resolved.

`graph query` returns the files whose path or excerpt (first 4,000 characters) contains your term, with their edges. An approved graph is staged as `codekb/graphs/graph.json`. CodeKB is separate: `codekb draft` does not read `graph.json`. See [source graph and tools](docs/source-tools.md).

## CodeKB

CodeKB is a set of nine Markdown documents that explain one repository. Each statement cites a file and line as evidence (a "Nothing found" item records the searched range instead). They are saved under `codekb/docs/`. A normal run never creates them.

### The documents

"Typical use" is a suggestion, not something the tool enforces.

| Document | What it covers | Typical use |
| --- | --- | --- |
| `business-overview.md` | Business domain, purpose, key functionality | Orienting a newcomer |
| `architecture.md` | System overview, component relationships, data flow, main business flows (with diagrams) | Design discussion, estimating impact |
| `code-structure.md` | Modules, file classification, code patterns | Finding where to change |
| `api-documentation.md` | External and internal APIs, endpoints, contracts | Checking integrations and compatibility |
| `component-inventory.md` | Components and what they depend on | Checking the effect of a change |
| `technology-stack.md` | Languages, frameworks and libraries with versions | Setting up, planning upgrades |
| `dependencies.md` | External dependencies and dependencies between packages | Updating and auditing dependencies |
| `code-quality-assessment.md` | Tests, linting, CI/CD, documentation, technical debt | Planning improvements |
| `reverse-engineering-timestamp.md` | Commit, coverage and evidence record (written by Factory) | Checking freshness and unread parts |

### From draft to saved documents

```mermaid
flowchart LR
  D[codekb draft<br>the author writes 8 documents] --> R[Another session<br>reviews]
  R -->|findings| F[The author fixes] --> R
  R -->|pass| H[codekb show<br>you read it] --> S[codekb save<br>approve in a terminal, staged] --> T[codekb status<br>check freshness]
  R -->|BLOCK| N[--continue-draft] --> F
  T -->|stale| D
```

```sh
python3 plugins/factory/bin/factory codekb draft \
  --repo /path/to/application --language en --allow-model-data
python3 plugins/factory/bin/factory codekb show --repo /path/to/application --draft DRAFT_ID
python3 plugins/factory/bin/factory codekb save \
  --repo /path/to/application --draft DRAFT_ID --approve DIGEST
```

- A person runs `save` in their own terminal and types a confirmation code at least nine times. Committing is up to you.
- A run reads CodeKB only in `requirements` and `spec`, up to 48,000 bytes, and only documents that are `current` and have an approval record in your clone.
- There is a limit on how much source is read, so parts of a large repository stay unread. A passing review does not mean the documents are free of errors.

**How long it takes:** one private TypeScript repository with 79 files, using Claude Code and `--parallel 3`, took about 34 model calls and about 3 hours 13 minutes. This is a single measurement, and other repositories may differ. `--max-minutes` limits the whole command, and the same command resumes an interrupted draft.

See [CodeKB](docs/codekb.md) (in Japanese).

### Detect when CodeKB drifts from the code

`codekb status` compares the source CodeKB was written from with the source at `HEAD`.

| `status` | Meaning |
| --- | --- |
| `current` | The source has not changed |
| `stale` | Committed source has changed |
| `missing` | Not created yet |
| `unknown` | Cannot be checked (see `reason`) |

- **The exit code is 0 in every state.** Automation has to read `status` from the JSON output.
- Any committed file change makes it `stale`, including a documentation-only change, except changes to files Factory generates, such as CodeKB itself.
- A run does not receive `stale` documents, so outdated text does not reach a stage.
- **It cannot be regenerated automatically.** Regenerating needs model-data consent and time, saving needs a person at a terminal, and there is no incremental update.

The examples below therefore **only warn**; they do not block commits or merges. Regenerate at milestones such as releases. Dark Factory ships no hooks, so copy these into your application. Point `DARK_FACTORY` at your dark-factory clone (the default is `$HOME/dark-factory`). If no clone is found, nothing is printed. `python3` must be 3.11 or later; when the state cannot be checked, the script prints `CodeKB: check_failed`.

<details>
<summary>1. Shared script (used by the other three)</summary>

Save it as `scripts/codekb-status.sh` in your application.

```sh
#!/bin/sh
# scripts/codekb-status.sh: prints one line only when the CodeKB needs attention. Never fails.
factory="${DARK_FACTORY:-$HOME/dark-factory}/plugins/factory/bin/factory"
[ -f "$factory" ] || exit 0
python3 "$factory" codekb status --repo "${1:-.}" 2>/dev/null | python3 -c '
import json, sys
try:
    state = json.load(sys.stdin)["status"]
except Exception:
    state = "check_failed"
if state in ("stale", "unknown", "check_failed"):
    print("CodeKB: " + state)
'
exit 0
```

</details>

<details>
<summary>2. Git post-commit hook (commits by you, Claude Code or Codex)</summary>

Save it as `post-commit` in the folder that `git rev-parse --git-path hooks` prints, and run `chmod +x` on it. If a `post-commit` already exists, do not overwrite it. If it is a shell script, add the last two lines to it, before any `exit`; if it is written in another language, call those two lines from it. Each clone sets up its own hooks.

```sh
#!/bin/sh
root="$(git rev-parse --show-toplevel)"
sh "$root/scripts/codekb-status.sh" "$root" >&2
```

</details>

<details>
<summary>3. Claude Code PostToolUse hook</summary>

After Claude Code runs `git commit`, this tells Claude the result. It acts only when the command contains the text `git commit` (not `git -C ... commit` or an alias), and it checks the project folder. First save this as `scripts/codekb-claude-hook.py`.

```python
#!/usr/bin/env python3
# scripts/codekb-claude-hook.py
import json, os, subprocess, sys

event = json.load(sys.stdin)
if "git commit" not in event.get("tool_input", {}).get("command", ""):
    sys.exit()
root = os.environ.get("CLAUDE_PROJECT_DIR", ".")
result = subprocess.run(["sh", os.path.join(root, "scripts/codekb-status.sh"), root],
                        capture_output=True, text=True, timeout=50)
message = result.stdout.strip()
if message:
    print(json.dumps({"systemMessage": message, "hookSpecificOutput": {
        "hookEventName": "PostToolUse", "additionalContext": message}}))
```

Then add this to `.claude/settings.json`. If the file or a `PostToolUse` list already exists, add the entry instead of replacing it.

```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "[ ! -f \"$CLAUDE_PROJECT_DIR/scripts/codekb-claude-hook.py\" ] || python3 \"$CLAUDE_PROJECT_DIR/scripts/codekb-claude-hook.py\"",
            "timeout": 60
          }
        ]
      }
    ]
  }
}
```

</details>

<details>
<summary>4. GitHub Actions (warn on pull requests)</summary>

It calls no model and uses no credentials. A failed check never fails the pull request check. Expect a warning on almost every pull request that changes source. The Dark Factory version is pinned by tag.

```yaml
# .github/workflows/codekb-status.yml
name: CodeKB status
on: pull_request
permissions:
  contents: read
jobs:
  codekb:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        continue-on-error: true
      - name: Warn when the CodeKB needs attention
        continue-on-error: true
        run: |
          git clone --depth 1 --branch v0.17.1 \
            https://github.com/yoshidashingo/dark-factory.git "$RUNNER_TEMP/dark-factory" ||
            { echo "::warning::CodeKB: check_failed"; exit 0; }
          message="$(DARK_FACTORY="$RUNNER_TEMP/dark-factory" sh scripts/codekb-status.sh .)" ||
            message="CodeKB: check_failed"
          if [ -n "$message" ]; then echo "::warning::$message"; fi
```

</details>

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

Keep it outside the application repository. It needs `static`, `acceptance` and `red_team` checks. Adapt `examples/cli-preview-recipe.json` from the source checkout, which tests dark-factory itself. The ZIPs omit `examples/` and all other repository scripts.

For any change beyond ordinary documentation, the `acceptance` checks must also list every affected file in `regression_paths`, as exact paths without wildcards. Affected files include those that depend on the changed code. If one is missing, the run stops before preview and you need a new run with a corrected recipe; the recipe check below does not detect this. See [acceptance checks and affected files](docs/change-risk.md).

```sh
python3 -I -S -B scripts/factory_recipe_check.py \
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

## OpenCode

**At the time of the 0.17.4 candidate review, installation, updates and skill invocation with the actual OpenCode v2.7.0 CLI remain unverified.**

The OpenCode package targets [OpenCode v2.7.0](https://github.com/anomalyco/opencode/releases/tag/v2.7.0). It provides eight [local skills](https://opencode.ai/docs/skills/) and the Factory CLI. Factory still uses Codex CLI or Claude Code for model stages. Finding a compatible skill in `.agents/skills` or `.claude/skills` alone does not install this package.

1. Follow the [package integrity and installation steps](docs/packaging.md#install-the-opencode-package) to verify `factory-0.17.4-opencode.zip` and its provenance against the trusted release version, commit and SHA-256. Extract it into a new version-specific directory outside the application.
2. Add the **absolute** path to its `plugins/factory/skills` directory once to the `skills` array in your OpenCode `opencode.json` or `opencode.jsonc`. Preserve other entries. The local ZIP does not use `opencode plugin add` or `plugin update`.
3. Restart OpenCode and check that all eight IDs point to this installation. In a trusted project, try `@factory-status` with an existing run ID. For the other skills in the table above, replace `factory:` with `@factory-`.
4. To update, verify and extract the new release separately, replace only that array entry, restart and check the paths again. Keep the previous folder to roll back by restoring its entry.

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

### Error and stop codes

<details>
<summary>Codes you may see and what to do</summary>

These are the main codes. A command error appears in `reason_code` or `error`; a stopped run shows `stop_gate.reason` in `status`. When the output has a `next_action`, follow it.

| Code | Meaning and action |
| --- | --- |
| `storage_migration_required` | Storage from 0.17.0 or earlier is present. Run `factory storage migrate --repo <app>` |
| `snapshot_capacity_exceeded` | More than 2,000 tracked files or 16 MiB. Reduce them and start a new run ([#164](https://github.com/yoshidashingo/dark-factory/issues/164)) |
| `sensitive_path` | A committed file looks like a credential ([what to do](docs/runtime-controls.md#files-that-stop-source-analysis)) |
| `unborn_branch` | The current branch has no commit. Switch to one that does |
| `unsupported_platform` | Not macOS, Linux or WSL |
| `agent_runtime_unavailable` | The model CLI cannot be used. Check its version, sign-in and connection ([#155](https://github.com/yoshidashingo/dark-factory/issues/155)) |
| `recipe_required` / `recipe_invalid` | The recipe is missing or refused. Read `recipe_error` and fix it. A new `start` reports `reason_code` `run_not_created` with `next_action` `correct_recipe_then_retry_start` |
| `issue_scope_incomplete` | The files declared by the Issue could not all be supplied. Fix the declaration or split the Issue |
| `review_blocked` / `spec_review_blocked` | A review failed. Fix the cause, then [rerun the stage](#rerun-a-stage-after-a-block) |
| `clarification_required` | Answer the question |
| `operator_approval_required` / `change_risk_approval_required` | A person's approval is needed |
| `change_risk_coverage_unresolved` | The impact could not be analyzed. Approval cannot waive it; fix the cause and start a new run |
| `stage_running` / `stage_lease_expired` | A stage is running, or its process stopped. Confirm it has ended, then rerun |
| `human_confirmation_required` | A person must run `codekb save`, `domain apply`, `interventions` or `improvement` in an interactive terminal. `approval`, `expectations`, `clarify answer`, `issue-release` and `queue abandon` report `error` `operation_failed` with `error_type` `HumanConfirmationError` |

`reason_code` from `codekb` commands:

| Code | Meaning and action |
| --- | --- |
| `model_timeout` | One call timed out. Raise `--agent-timeout` and run the same command |
| `time_limit_reached` | `--max-minutes` was reached. Follow the `stopped` line |
| `source_changed` / `store_changed` | The source or saved documents changed after the draft. Draft again |
| `draft_already_running` | The same draft is running elsewhere |
| `review_unread` | A review verdict could not be read. [Do not work around the stop](docs/codekb.md#作成とレビュー) |
| `save_interrupted` | A save stopped partway ([recovery](docs/codekb.md#保存の仕組み)) |
| `uncommitted_deletion` | Deletion of the nine documents is staged. Commit or restore it |
| `private_storage_unsafe` | A private folder has wrong permissions or is a link. Fix the permissions |

</details>

## Safety and approvals

- **Independent review.** A separate reviewer evaluates every stage, and the required checks run before the next stage.
- **Human approval.** Actions such as stage approval, `hold` release, answers and saving knowledge require a one-time code typed in a person's own terminal. This is a procedural control, not authentication: a process that drives a pseudo-terminal could answer it. Do not let an agent run these commands.
- **Risk.** Medium risk and above requires acceptance tests mapped to every affected file. High risk also requires two independent reviews and rollback approval. It includes changes to payments, authentication, databases, tests, check or CI configuration and agent instructions. `unknown` risk stops before preview, and approval cannot waive it. Detection is heuristic, so a lower rating does not mean a change is safe ([change risk](docs/change-risk.md)).
- **Model tools.** With Codex, Factory confirms that prohibited tools are disabled before it sends data. With Claude Code, it requests a session without tools and rejects the response if one was used.
- **Credentials.** The credential check knows only common forms. It is not a complete secret scan.
- **Docker.** Previews run without network access, as a non-root user, on a read-only copy. Factory never pulls images or connects to a remote Docker.

## Commands

<details>
<summary>Subcommands of <code>factory</code></summary>

`python3 plugins/factory/bin/factory <command> --help` shows the options.

| Command | What it does |
| --- | --- |
| `workflow` | Show the stage and gate definitions |
| `start` | Create or resume a run and go to the stage you name |
| `stage` | Run one stage |
| `issue` / `issue-release` | Bind an Issue to a run / release an Issue hold |
| `status` | Show a run's state |
| `clarify` | Show and answer a requirements question |
| `approval` / `expectations` | Operator approval / fix expected results before implementation |
| `requirement-evidence` | Read the candidate requirements of a blocked attempt |
| `serve` | Open a verified preview |
| `graph` | Query, export and publish the source graph |
| `codekb` | Draft, show, save, check freshness and check candidates |
| `domain` | Manage domain knowledge and propose Issue splits |
| `queue` | Process several Issues in order |
| `assets` | Read and publish committed metadata |
| `storage` | Migrate from the old storage layout |
| `interventions` / `retrospective` / `improvement` | Record human operations, look back, track improvements |
| `delivery` | Delivery receipts |
| `self-host` | Inspect the self-host runner |

</details>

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
- [CodeKB](#codekb): generate, review and save documents that explain a repository.
- [Local queue](docs/issue-intake.md#automatic-dispatch): process several Issues in dependency order. A stopped run is held for inspection while independent entries continue. Model-data consent and human approvals still apply.

## Where the code is

| Path | Contents |
| --- | --- |
| [`plugins/factory/factory/`](plugins/factory/factory) | The Python package that does the work |
| [`plugins/factory/bin/factory`](plugins/factory/bin/factory) | Command-line entry point |
| [`plugins/factory/skills/`](plugins/factory/skills) | Skills for Claude Code and Codex, also used to generate the OpenCode skills |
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

## License

AI Dark Factory is released under the [MIT License](LICENSE).
