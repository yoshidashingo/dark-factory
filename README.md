<h1 align="center">Factory</h1>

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
<a href="#start-from-an-empty-project">Empty project</a> •
<a href="#add-it-to-a-prototype">Prototype</a> •
<a href="#from-an-issue-to-a-report">Issue to report</a> •
<a href="#features">Features</a> •
<a href="#when-a-run-stops">When a run stops</a> •
<a href="#safety-and-approvals">Safety</a> •
<a href="#guides">Guides</a>
</p>

Factory takes an Issue through requirements, a specification, code and tests, and stops whenever a check, an independent AI reviewer or a person has not approved the current step. Use it when you want AI to propose a change but need to see the evidence before you accept it. Run it from the command line, Claude Code, Codex or [OpenCode](#opencode).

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
- **It does not** merge or deploy. It pushes and opens a pull request only when you ask: `delivery pr-create` after the run passed, or `start --create-pr` when you start it ([publishing](docs/delivery.md#publish-a-passed-run-as-a-pull-request)). `delivery pr-status` then reads the pull request's checks and reviews without writing anything ([follow-up](docs/delivery.md#follow-up-the-pull-request)). It cannot start from an existing pull request or branch ([entry points](docs/entry-points.md)).
- **You still decide.** Reviews and checks can miss problems. Have a person confirm the behavior against real-world examples.

Three terms appear throughout. A **run** is one pass through these stages, pinned to one commit. A **gate** is a condition that must pass before the next stage. A **recipe** is a JSON file you write that says how to preview and test your application in Docker.

The [design principles](docs/principles.md) explain why it is built this way. [How it works and main features](docs/features.md) has the architecture diagram and the conditions of each stage.

## Ways to start a request

| What you want | How to start |
| --- | --- |
| Build something new, with no code yet | Follow [Start from an empty project](#start-from-an-empty-project). |
| Continue from a working prototype | Follow [Add it to a prototype](#add-it-to-a-prototype). |
| Look into an application without an Issue | `start` (`factory:start`). It stops after analysis and the source graph. |
| Make a change from a GitHub Issue | `start --issue`. To attach an Issue to an existing run, use `issue` (`factory:issue`). |
| Try it without filing an Issue | Pass `--issue owner/repo#number` together with the request as JSON in `--issue-fixture`. |
| Split a large request | `factory:issue-refine` proposes small Issues. File them, then `queue` processes them in order. |

It cannot start from an existing pull request or branch, or read Jira or Backlog ([entry points](docs/entry-points.md), in Japanese).

## Before you start

| To do this | You need |
| --- | --- |
| Look around | Git and Python 3.12 or 3.14 (no other version is supported) |
| Analyze an application | One signed-in model CLI: Codex CLI 0.162.1 (default), or Claude Code 2.1.351 or later 2.x |
| Read a GitHub Issue | `gh`, signed in, and an application whose `origin` is the Issue's `github.com` repository |
| Create a pull request | `gh`, signed in with permission to push to the `origin` repository and open pull requests |
| Preview, verify and serve | A local Docker Engine, a recipe, and the image it names already on your computer |

The application must be a Git repository with at least one commit. Analysis stops if the name or content of a committed file matches the credential check ([what to do](docs/runtime-controls.md#files-that-stop-source-analysis)).

A run that you start with a recipe can target a commit of at most **2,000 files and 16 MiB in total**. Each path counts, even when several files share the same content. The [reference](docs/reference.md#size-check-of-the-commit) says when this is checked.

Factory runs on macOS and Linux, and on Windows through WSL. Version 0.15.0 was tested only on Linux. Test results for 0.16.0, 0.17.0, 0.17.1 and 0.17.2 are not recorded here yet. For 0.17.4, see [what was tested](docs/compatibility.md#0174で確かめたこと) (in Japanese) ([all results](docs/compatibility.md), [platforms](docs/runtime-controls.md#platforms)).

## Quick start

Clone the repository, show the stages and check your tools. These commands send nothing to a model.

When the Docker CLI points at a local Docker daemon, the doctor (`factory_doctor.py`) connects to it to read its version. Run the doctor only in a dedicated, isolated environment. Skip it on a shared Mac.

```sh
git clone https://github.com/yoshidashingo/factory.git
cd factory
python3 plugins/factory/launcher/factory workflow
# Dedicated, isolated environment only
python3 -I -S -B scripts/factory_doctor.py --json
```

Next, analyze an application. Run the `factory` and `scripts/` commands below from the factory clone, and point `--repo` at the application.

> **`--allow-model-data` is your consent to send data to a model.** The data includes committed source code, Issue text and your answers to questions. It goes through Codex CLI by default. To use Claude Code instead, add `--agent-runtime claude-code` to every command that has `--allow-model-data`. Do not use Claude Code where your organization manages its hooks, because a hook can receive the data. See [agent runtime](docs/runtime-controls.md#agent-runtime). A stage that a review blocks is [repaired and reviewed again](docs/runtime-controls.md#automatic-repair), so one stage of `requirements`, `spec` or `implement` can take up to three attempts, each making separate worker and reviewer requests; `--no-auto-repair` stops at the `BLOCK`.

```sh
python3 plugins/factory/launcher/factory start \
  --repo /path/to/application --through graph --allow-model-data
```

This builds a graph of definitions, references and dependencies, then stops. It also stages `codekb/graphs/graph.json` in the application repository. Search the graph with the `run_id` from the output.

```sh
python3 plugins/factory/launcher/factory graph query \
  --repo /path/to/application --run RUN_ID checkout
```

## Start from an empty project

These steps start with no code at all. In the example, the first feature creates `price.py` and `app.py`.

1. **Create the repository and write `README.md`.** Write four things: the purpose of the application, who uses it, the first feature, and what is not decided yet. Mark each undecided point as "undecided".

   ```sh
   git init /path/to/my-app
   ```

2. **Add the starter files and create the first commit.** `scaffold` creates the starter files that a repository without code is missing. The content comes from fixed templates, and no model is called. Existing files are never overwritten or appended to.

   ```sh
   # List the files. Nothing is written
   python3 plugins/factory/launcher/factory scaffold --repo /path/to/my-app --language python --manifest --ci
   # Run this in your own terminal. It shows the content and writes after you type the code shown
   python3 plugins/factory/launcher/factory scaffold --repo /path/to/my-app --language python --manifest --ci --apply
   ```

   | Options | Files |
   | --- | --- |
   | Always | `.gitignore`, `.gitattributes`, `.editorconfig`, `README.md`, `AGENTS.md`, `CLAUDE.md` |
   | `--manifest` (with `--language python` or `node`) | `pyproject.toml` or `package.json` |
   | `--ci` (with `--language python` or `node`) | `.github/workflows/tests.yml`, which runs the tests |
   | `--license mit --license-holder NAME` | `LICENSE.txt` |

   `--language` is `python`, `node` or `none`, and `--apply` requires it. Leave a file out with `--skip PATH`. `--apply` only writes files; it does not stage or commit. Read them, then commit them by name.

   ```sh
   git -C /path/to/my-app add README.md .gitignore .gitattributes .editorconfig AGENTS.md CLAUDE.md pyproject.toml .github/workflows/tests.yml
   git -C /path/to/my-app commit -m "Start project"
   ```

   Without a commit, `start` stops with `initial_commit_required` and lists the missing starter files in `starter_files`.

   Notes on `scaffold`:

   - It works only in a repository that has no commit, or whose only committed file is `README.md`, and that holds no other code. Once the first commit holds anything besides `README.md`, it refuses. Give `--manifest`, `--ci` and `--license` before the first commit.
   - Files that Git ignores are not considered when it decides whether there is code. An ignore rule can also keep a created file out of `git add`, so check `git status` before you commit.
   - Put Python tests directly in `tests/`. The `--ci` step does not find tests in folders below it.
   - With `--ci`, a change to anything other than Python, or to a repository whose code uses `importlib.import_module` or a similar function, is rated `high` and needs a person's approval. The workflow's `permissions:` matches the authentication words.
   - `--apply` does not work on native Windows. Use WSL.

   The files below stop the run or need approval when Factory creates them later. To have them from the start, create them with `scaffold`, or write and commit them yourself.
   - `package.json`, `pyproject.toml`, test configuration files and test files (for example, files in `tests/` and `test_*.py`): the change is rated `high` and needs two independent review passes and a person's rollback approval ([change risk](docs/change-risk.md), in Japanese).
   - `.github/`, `.claude/`, `AGENTS.md` and `CLAUDE.md`: a change that Factory proposes cannot create them.

   You can commit images, fonts and PDF files. The model does not see the contents of binary ones, and a change cannot rewrite or delete them (a text-only PDF or an `.svg` is sent to the model as text). Do not commit other binary files (such as `.so` or `.zip`) or symbolic links. With even one, a code change does not reach preview ([other files that stop the run](docs/reference.md#files-that-stop-the-run-even-when-the-list-is-complete)).

3. **Write the first feature as one GitHub Issue.** One Issue covers one screen or one calculation. Set the repository's `origin` to the GitHub repository that holds the Issue. Write three things in it:
   - The names of the files to create (for example, `price.py` and `app.py`)
   - The acceptance conditions, each as an input and its expected output (for example, `total(100, 3)` returns `300`)
   - What is out of scope (for example, authentication and saving data)

4. **Write a recipe outside the application repository.** [1. Write a recipe](#1-write-a-recipe) lists the checks it needs and the command that checks its format. List every file name from step 3 in `regression_paths` of the `acceptance` checks, including files that do not exist yet. Also list the committed files that use the files to create, directly or through other files. If at least one file, such as HTML or JavaScript, is not Python, a document, or a data or configuration file (`.json`, `.toml`, `.yaml`, `.gitignore` and so on), list every file except documents. The same applies when you change a data or configuration file. If one is missing, the run stops before preview. [Files to list in `regression_paths`](docs/reference.md#files-to-list-in-regression_paths) has the exact conditions.

   ```json
   "regression_paths": ["price.py", "app.py"]
   ```

   With files from `scaffold`, the list depends on the language.
   - Python: you do not need to add any of the created files, even with `--manifest`, `--ci` and `--license`.
   - Node.js (JavaScript): besides the files to create, list `.gitignore`, `.gitattributes`, `.editorconfig`, and `package.json` and `.github/workflows/tests.yml` if you created them. `README.md`, `AGENTS.md`, `CLAUDE.md` and `LICENSE.txt` are documents and are not listed.

   A `package.json` created by `--manifest --language node` declares a test command (`npm test`), so the recipe also needs `repository_test`: the check that runs it, or the reason to leave it out ([repository tests](docs/runtime-controls.md#repository-tests-and-sandbox-limits)).

   If a check's command (`argv`) contains the path of a file to create, the change is rated `high`. Instead of `["python3", "price.py"]`, import the file and check it like this.

   ```json
   "argv": ["python3", "-c", "from price import total; assert total(100, 3) == 300"]
   ```

   The preview has no network access. Prepare a local Docker image that already contains the libraries the application uses.

5. **Follow steps 2 to 6 of [From an Issue to a report](#from-an-issue-to-a-report).** Start a new run with `start --issue` instead of continuing the quick start run.

6. **Merge the result.** Factory stages files under `codekb/` in the application. Read them, and commit them if you want to keep them. If not, the first line below returns `codekb/` to the last commit and deletes the files that were created. The run records (`codekb/state/`) stay. If you only unstage the files and leave them there, the next run stops at `graph` (`asset_publication_failed`). Then merge.

   ```sh
   git -C /path/to/my-app restore --staged --worktree codekb
   git -C /path/to/my-app merge factory/RUN_ID
   ```

For the second feature and later ones, repeat steps 3 to 6. Start each run from the commit after the merge. In `regression_paths`, also list the existing files that use the files you change, directly or through other files, as in step 5 of "Add it to a prototype" below.

We confirmed that these steps go from `analyze` to `report`, starting with only `README.md`, with test stand-ins for the model responses and Docker. Starting with the files from `scaffold`, we confirmed them up to `preview` with the same stand-ins. We have not confirmed them with a real model and real Docker.

## Add it to a prototype

These steps continue development from a working prototype. The step numbers match the [adoption guide](docs/prototype-to-production/README.md) (in Japanese), which has the full code, Issues and recipes of two prototypes and the results of running them.

1. **Commit the prototype.** Factory reads only committed files. Leave out `.env`, keys, customer information and real data. Images, fonts and PDF files can be included (the model does not see the contents of binary ones; a text-only PDF is sent). Leave out other binary files, and symbolic links, too. With even one, a code change does not reach preview ([other files that stop the run](docs/reference.md#files-that-stop-the-run-even-when-the-list-is-complete)). Add files by name, and read the staged content before you commit.

   ```sh
   git -C /path/to/prototype init
   git -C /path/to/prototype add app.py progress.py
   git -C /path/to/prototype diff --cached
   git -C /path/to/prototype commit -m "Record prototype"
   ```

2. **Describe the prototype in `README.md` and commit it.** Write three things: the role of each file, what is decided, and what is not decided yet.

3. **Build the source graph.** Step 6 uses the `run_id` from the output.

   ```sh
   python3 plugins/factory/launcher/factory start \
     --repo /path/to/prototype --through graph --allow-model-data
   ```

4. **Write the change as one GitHub Issue.** The first Issue changes one function or one screen. Write the paths of the files to change, examples of inputs and expected outputs, and what is out of scope. Write each path from the repository root and enclose it in backticks (for example, `src/price.py`). Do not start with payments, authentication or databases, because those changes are rated `high`.

5. **Write a recipe outside the prototype repository.** In `regression_paths`, list the files to change and the files that use them, directly or through other files. List every file except documents if either of these is true.
   - The prototype has a file that is not Python, a document, or a data or configuration file such as `.json`, `.toml`, `.yaml` or `.gitignore` (for example, HTML or JavaScript)
   - Its Python code calls `eval`, `exec`, `importlib.import_module` or a similar function

   `regression_paths` does not accept `.env.example` or a file whose path contains `[`, such as `[slug]` in Next.js. In a prototype that has to list one of them, a code change stops before preview. [Files to list in `regression_paths`](docs/reference.md#files-to-list-in-regression_paths) defines a document and gives the files that are not accepted and the limits.

   If a check's `argv` contains the path of a file to change, the change is rated `high`.

6. **Attach the Issue to the run from step 3 and continue to the specification.**

   ```sh
   python3 plugins/factory/launcher/factory issue \
     --repo /path/to/prototype --run RUN_ID --issue "owner/repository#123" \
     --recipe /path/to/recipe.json --through spec --allow-model-data
   ```

7. **Implement.** Follow [step 3 of From an Issue to a report](#3-implement). If the change is rated `high`, a person approves it in [step 4](#4-approve-a-high-risk-change).

8. **Preview, verify and report.** Follow [step 5](#5-preview-verify-and-report).

9. **Have a person check and merge the result.** Check it as in [step 6](#6-look-at-the-result), then merge it as in step 6 of [Start from an empty project](#start-from-an-empty-project).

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

Keep it outside the application repository. It needs `static`, `acceptance` and `red_team` checks. Adapt `examples/cli-preview-recipe.json` from the source, which tests Factory itself. The release ZIPs do not contain `examples/`.

For any change beyond ordinary documentation, the `acceptance` checks must also list every affected file in `regression_paths`, as exact paths without wildcards. Affected files include those that depend on the changed code. If one is missing, the run stops before preview and you need a new run with a corrected recipe; the recipe check below does not detect this. See [files to list in `regression_paths`](docs/reference.md#files-to-list-in-regression_paths) for which files to list, and [change risk](docs/change-risk.md) (in Japanese) for the format.

```sh
python3 -I -S -B scripts/factory_recipe_check.py \
  --repo /path/to/application --recipe /path/to/recipe.json
```

This command checks the recipe format, and the number of files and total size of the current commit (`HEAD`). It does not look at uncommitted changes. When `accepted` in the output is `false`, look up the values of `errors` in the [reference](docs/reference.md#doctor-and-recipe-check-tools).

If the application declares tests (`package.json` `scripts.test`), the recipe must name the check that runs them, or waive them with a reason. `implement` runs that check on the candidate before the independent review. A `sandbox` entry raises the memory, CPU, process and `/tmp` limits when the tests need more. See [repository tests and sandbox limits](docs/runtime-controls.md#repository-tests-and-sandbox-limits).

```json
"repository_test": {"check_id": "repository-test"},
"sandbox": {"memory_mb": 4096, "cpus": 4, "pids": 1024, "tmpfs_mb": 1024}
```

With `--agent-runtime claude-code`, calls request the effort `high`; [`FACTORY_CLAUDE_EFFORT`](docs/runtime-controls.md#agent-runtime) changes it.

### 2. Create the specification

Pass the recipe now: a run whose specification passed without one cannot reach preview.

```sh
python3 plugins/factory/launcher/factory start \
  --repo /path/to/application --issue "owner/repository#123" \
  --recipe /path/to/recipe.json --through spec --allow-model-data
```

To continue the run from the quick start, use `issue --run RUN_ID` in place of `start`. You can also give the Issue as its exact URL, or as `#123` for the repository in `origin`.

An agent and an independent reviewer must both decide `adopt`; otherwise the run stops. Factory reads only that Issue and the comments you select. It cannot read Jira or Backlog. Before you copy anything into an Issue, check who can see it, and copy only what may be shared. See [Issue intake](docs/issue-intake.md).

### 3. Implement

Read the specification result, then continue the same run without `--issue`. This produces a proposed diff and a risk assessment.

```sh
python3 plugins/factory/launcher/factory start \
  --repo /path/to/application --run RUN_ID \
  --recipe /path/to/recipe.json --through implement --allow-model-data
```

### 4. Approve a high-risk change

Skip this step unless `status` reports that rollback approval is required. A person runs it in their own terminal and types the code shown there. See [change risk](docs/change-risk.md) for what the plan must say. If it reports only `recipe_required`, go to step 5, which supplies the recipe.

```sh
cat /path/to/rollback-plan.txt | python3 plugins/factory/launcher/factory approval approve \
  --repo /path/to/application --run RUN_ID --stage implement \
  --recipe /path/to/recipe.json --rollback-plan -
```

### 5. Preview, verify and report

This creates the review branch, runs the recipe's checks in Docker and writes the report.

```sh
python3 plugins/factory/launcher/factory start \
  --repo /path/to/application --run RUN_ID \
  --recipe /path/to/recipe.json --through report --allow-model-data
```

### 6. Look at the result

`status` prints the location of the report as `report_path`. `serve` opens the preview on your computer only and stops after one hour by default.

```sh
python3 plugins/factory/launcher/factory status --repo /path/to/application --run RUN_ID
git -C /path/to/application show factory/RUN_ID
python3 plugins/factory/launcher/factory serve \
  --repo /path/to/application --run RUN_ID --recipe /path/to/recipe.json
```

To change a result that has already passed review, edit the Issue and start a new run.

## Use it from Claude Code or Codex

Register the GitHub repository with the client you use. After the version number goes up, the update commands install the new version. They install the content of the `main` branch at the time you run them.

**Claude Code**

Install:

```sh
claude plugin marketplace add https://github.com/yoshidashingo/factory.git --scope user
claude plugin install factory@factory --scope user --yes
```

Update:

```sh
claude plugin marketplace update factory
claude plugin update factory@factory --scope user
```

**Codex**

Install:

```sh
codex plugin marketplace add https://github.com/yoshidashingo/factory.git
codex plugin add factory@factory
```

Update:

```sh
codex plugin marketplace upgrade factory
codex plugin add factory@factory
```

**If you run the launcher directly:** in the versions after 0.18.8 it moves from `plugins/factory/bin/factory` to `plugins/factory/launcher/factory`. Update scripts and notes that point at an installed copy. claude.ai, including the desktop app, refuses a plugin that has a top-level `bin/` directory. Claude Code also no longer adds a bare `factory` command to `PATH`.

**If you installed 0.17.x or earlier:** the marketplace was renamed from `dark-factory` to `factory` in 0.18.0, so the update commands above do not move an old installation. Remove it once and install again, for each client you use. Stored data and keys stay where they are. A run from 0.17.x whose change risk was rated `medium` or `high` cannot continue to preview or delivery; start a new run ([change risk](docs/change-risk.md)).

```sh
claude plugin uninstall factory@dark-factory --scope user
claude plugin marketplace remove dark-factory
claude plugin marketplace add https://github.com/yoshidashingo/factory.git --scope user
claude plugin install factory@factory --scope user --yes
```

```sh
codex plugin remove factory@dark-factory
codex plugin marketplace remove dark-factory
codex plugin marketplace add https://github.com/yoshidashingo/factory.git
codex plugin add factory@factory
```

Restart running sessions after installing or updating.

The [reference](docs/reference.md#more-on-installing-and-updating-the-plugin) explains how to get changes from `main` under the same version number, switch from a local folder, and install from a local clone or release ZIP.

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

With the actual OpenCode v2.7.0 CLI, a new installation of 0.17.4, an update and the loading of all eight skills were tested on Linux x86_64 and macOS arm64. The update started from an unreleased build of 0.17.4. **Calling a skill so that a model runs it was not tested** ([results](docs/compatibility.md#0174で確かめたこと), in Japanese).

The OpenCode package targets [OpenCode v2.7.0](https://github.com/anomalyco/opencode/releases/tag/v2.7.0). It provides eight [local skills](https://opencode.ai/docs/skills/) and the Factory CLI. Factory still uses Codex CLI or Claude Code for model stages. Finding a compatible skill in `.agents/skills` or `.claude/skills` alone does not install this package.

1. Follow the [package integrity and installation steps](docs/packaging.md#install-the-opencode-package) to verify `factory-opencode.zip` from the [release](https://github.com/yoshidashingo/factory/releases) and its provenance against the trusted release version, commit and SHA-256. Extract it into a new version-specific directory outside the application.
2. Add the **absolute** path to its `plugins/factory/skills` directory once to the `skills` array in your OpenCode `opencode.json` or `opencode.jsonc`. Preserve other entries. The local ZIP does not use `opencode plugin add` or `plugin update`.
3. Restart OpenCode and check that all eight IDs point to this installation. In a trusted project, try `@factory-status` with an existing run ID. For the other skills in the table above, replace `factory:` with `@factory-`.
4. To update, verify and extract the new release separately, replace only that array entry, restart and check the paths again. Keep the previous folder to roll back by restoring its entry.

## Features

Most guides are in Japanese. **(EN)** marks those in English.

### Built into every run

These always apply once the run reaches their stage.

| Feature | What it does | Details |
| --- | --- | --- |
| Code graph | Reads a pinned commit statically and maps its files and dependencies. Code dependencies are traced for Python only. | [Code graph](docs/features.md#code-graph) (EN) |
| Issue decision | Decides adopt, hold or reject before any work starts. The run continues only when an agent and an independent reviewer both adopt. | [Issue intake](docs/issue-intake.md) (EN) |
| Requirements questions | Stops when something important about behavior or an acceptance condition is unknown, and asks one question at a time, with choices and a recommendation. The same run resumes after your answer. | [Clarification and resuming](docs/clarification.md) |
| Independent review | A reviewer other than the author judges the result of all eight stages. | [Safety and approvals](#safety-and-approvals) |
| Change risk | Rates a change by what it affects and adds conditions as the risk rises. A change rated `unknown`, because its impact could not be analyzed, does not continue even with approval. | [Change risk and gates](docs/change-risk.md) |
| Human approval | Approving a high-risk change or answering a question takes a code shown in the person's own terminal. | [Safety and approvals](#safety-and-approvals) |
| Isolated preview and checks | Starts the changed application in Docker without network access and runs the recipe's checks. | [Runtime controls](docs/runtime-controls.md) (EN) |
| Resume and retry | Saves the state of a run and resumes where it stopped. A stage has three attempts per run. | [Retry conditions](docs/runtime-controls.md#timeouts-attempts-and-progress) (EN) |

### Used when you choose

These apply only when you ask for them or run a separate command.

| Feature | What it does | Details |
| --- | --- | --- |
| Skills for coding agents | Eight skills call the `factory` command from Claude Code, Codex and OpenCode. Model stages run through Codex CLI or Claude Code. | [Claude Code and Codex](#use-it-from-claude-code-or-codex), [OpenCode](#opencode) |
| Model runtime | Uses Codex CLI (the default) or Claude Code. You can also change the time limits of the stages, and the Codex effort with `FACTORY_CODEX_EFFORT` (default `high`; builds without the variable, up to 0.18.6, cannot read a run recorded with an effort other than `max`, and `FACTORY_CODEX_EFFORT=max` on every command of a run removes this obstacle; releases up to 0.17.2 also cannot read `codex-default` records). | [Agent runtime](docs/runtime-controls.md#agent-runtime) (EN) |
| CodeKB | Generates, reviews and saves nine documents that explain a repository. It can also detect when they drift from the code. | [Overview and drift detection](docs/features.md#codekb) (EN), [CodeKB](docs/codekb.md) |
| Request splitting and domain knowledge | Saves evidence-backed terms and rules, and refines a request into dependent Issue proposals. It creates nothing on GitHub. | [Domain knowledge](docs/domain-workflow.md) |
| Local queue | Processes several Issues in dependency order. A stopped run is held for inspection while independent entries continue. Model-data consent and human approvals still apply. | [Automatic dispatch](docs/issue-intake.md#automatic-dispatch) (EN) |
| Business rules | Approves and checks typed business rules. | [Business rules](docs/business-rules.md) |
| Acceptance evidence and expected results | Shows evidence per condition and fixes expected results before implementation. It can also test whether your checks notice a broken requirement. | [Acceptance evidence](docs/acceptance-evidence.md) |
| Traceability queries | Follows requirements, knowledge and code. | [Traceability queries](docs/traceability.md) |
| Delivery records | Creates verification receipts and an offline Draft PR plan, and publishes a passed run as a pull request when you ask. | [Delivery records](docs/delivery.md) (EN) |
| Run review and improvements | Records human operations, looks back at a run and keeps improvement candidates. | [Run review and improvements](docs/run-review.md) |
| Source and knowledge tools | Reads a pinned commit, reviews impact and records knowledge. | [Source graph and tools](docs/source-tools.md) (EN) |
| Evidence prefetch | Learns which file to give the analyze reviewer first. It is off by default. | [Evidence prefetch](docs/evidence-learning.md) (EN) |
| Operator commands | Runs the doctor and the recipe check, and shows the run list and metrics. | [Operator commands](docs/operator-tools.md) |
| Self-hosting | Makes changes to Factory with itself. A separate procedure covers verifying and promoting the candidate. | [Self-host operations](docs/self-hosting.md), [Self-host migration](docs/self-host-migration.md) |

The [reference](docs/reference.md) lists the `factory` subcommands and the places Factory writes to.

## When a run stops

Start with `status`. `stop_gate.reason` says why the run stopped. When there is a `next_action`, in `stop_gate` or at the top level of the output, follow it over the table below. `status` only reads; it never resumes or approves a run.

| Situation | What to do |
| --- | --- |
| **A review answer could not be read in full** (`guidance_code` is `review_unread`) | Do not retry or use `issue-release`; leave the run stopped. The verdict may have been `BLOCK`. A new run takes over neither that verdict nor any open finding, so it is not a safe recovery ([details](docs/runtime-controls.md#retry-reviews)). |
| **A question is waiting** | A person answers in their own terminal, then you resume the same run with its original scope (below). |
| **A review returned `BLOCK`** | `requirements`, `spec` and `implement` are [repaired automatically](docs/runtime-controls.md#automatic-repair). When that stops, fix the cause, then check the conditions below before rerunning that stage. |
| **The Issue was put on `hold`** | A person releases it with `issue-release`, then requests a new decision. The release alone does not continue the run ([Issue intake](docs/issue-intake.md)). |
| **The application changed** | A run stays on its original commit. Start a new run to use a newer one. |

The [reference](docs/reference.md#error-and-stop-codes) lists the stop codes and explains how to read `status.acceptance_mapping`.

### Answer a question and resume

- Read the question with `clarify show` and answer with `clarify answer` ([clarification](docs/clarification.md)).
- If you had run only `stage requirements`, rerun only that stage in the same run.
- Otherwise use `start --run RUN_ID` with the original `--through`, or without it if you gave none. Do not give `--issue` again.
- Keep the original `--recipe`, `--self-host-grant` and `--agent-runtime`. If you gave `--no-auto-repair`, give it again; the run does not save it. Add `--allow-model-data` only if your existing consent covers this same operation.
- Factory asks up to six questions per run, one at a time, each with choices and a recommendation. It asks when important behavior, an acceptance condition or product permission is undecided, or when sources contradict each other. It records a minor ambiguity as an assumption with a reason. The model judges what is important and what is minor. An ambiguity that the model does not notice is not recorded.

### Rerun a stage after a `BLOCK`

Use this after [automatic repair](docs/runtime-controls.md#automatic-repair) has stopped, or when you ran with `--no-auto-repair`. `--retry-reason` belongs to `stage`, not to `start`. Without a reason, a plain rerun of a blocked `requirements`, `spec` or `implement` repairs it or records why it cannot.

```sh
python3 plugins/factory/launcher/factory stage STAGE \
  --repo /path/to/application --run RUN_ID \
  --retry-reason review_feedback_applied --allow-model-data
```

- If you started the run with `--recipe`, `--holdout-scenario`, `--agent-runtime`, `--agent-timeout`, `--self-host-grant` or `--no-auto-repair`, give the same options again. Without `--no-auto-repair`, this command repairs a new `BLOCK` again.
- The reason is a fixed value. In `status`, find the last `blocked` entry in `stages.STAGE.history`. If `feedback_ids` or `failed_check_ids` names an ID, use `review_feedback_applied`; if neither does, use `independent_evidence_added`.
- When `implement` stops because an acceptance criterion was not met, or with `edit_rejected` in `stop_gate.failure_class`, `stages.implement.diagnostic` in `status` names the criterion or the rule ([how to read it](docs/reference.md#how-to-read-stagesimplementdiagnostic)).
- If the artifact is still the same as a blocked one, the run stops without another review. A missing or unsuitable reason also stops it.
- `preview` rebuilds the same candidate from the approved implementation. If only the reviewer blocked it, do not rerun it; start a new run. If a check failed, rerun it with `--retry-reason environment_recovered` only after you have fixed an environmental cause ([details](docs/runtime-controls.md#timeouts-attempts-and-progress)).
- A stage has three attempts per run, and a stop like the ones above still uses one.
- The report is built from the saved run, so the same records give the same report: do not rerun a blocked `report`. Start a new run ([exception](docs/runtime-controls.md#timeouts-attempts-and-progress)).
- The next reviewer must resolve the earlier `BLOCK` and clear every finding recorded with an ID; [some findings are recorded without one](docs/runtime-controls.md#retry-reviews).

## Safety and approvals

- **Independent review.** A separate reviewer evaluates every stage, and the required checks run before the next stage.
- **Human approval.** Approving a stage, releasing a `hold`, answering a question, saving domain knowledge or CodeKB, fixing independent expectations, recording an intervention, deciding on an improvement candidate and abandoning a queue entry each require a one-time code typed in a person's own terminal. This is a procedural control, not authentication: a process that drives a pseudo-terminal could answer it. Do not let an agent run these commands.
- **Risk.** Medium risk and above requires acceptance tests mapped to every affected file. High risk also requires two independent reviews and rollback approval. It includes changes to payments, authentication, databases, tests, check or CI configuration and agent instructions. `unknown` risk stops before preview, and approval cannot waive it. The rating compares the paths and content of the changed and affected files, and the paths named in the recipe's checks, with fixed rules. It does not detect a danger outside those rules, so a lower rating does not prove that a change is safe ([change risk](docs/change-risk.md)).
- **Model tools.** With Codex, Factory confirms that prohibited tools are disabled before it sends data. With Claude Code, it requests a session without tools and rejects the response if one was used.
- **Credentials.** The credential check detects only fixed names such as `.env` and `*.pem`, private key headers, known token formats such as those of GitHub, Slack and AWS, and quoted assignments such as `password="…"`. It does not detect a secret written in any other form.
- **Docker.** Previews run without network access, as a non-root user, on a read-only copy. Factory never pulls images or connects to a remote Docker.

## Guides

Open the guide for each feature from [Features](#features).

### How it works and why

| Guide | What it covers |
| --- | --- |
| [Design principles](docs/principles.md) (EN) | Why it is built this way: the ideas it adopted and where they came from |
| [How it works and main features](docs/features.md) (EN) | Architecture, stage conditions, the code graph, CodeKB and drift-detection examples |
| [Reference](docs/reference.md) (EN) | Commands, stop codes, files to list in `regression_paths`, what Factory writes and where the code is |
| [Software factory definition](docs/software-factory-definition.md) | How StrongDM, Sonar and Hassan et al. define it |
| [Lean and Dafny](docs/lean-and-dafny.md) | Choosing a formal verification tool |

### First steps

| Guide | What it covers |
| --- | --- |
| [Entry points](docs/entry-points.md) | Where each kind of request starts, and what is out of scope |
| [Adoption guide](docs/prototype-to-production/README.md) | Details of [Add it to a prototype](#add-it-to-a-prototype), with the code and results of two prototypes |

### Verification and release

| Guide | What it covers |
| --- | --- |
| [Verification scope](docs/verification.md) | Verification records of earlier versions |
| [Local CI contract](docs/local-ci-contract.md) | Reproducing the same checks locally |
| [Evaluation corpus](docs/evaluation.md) | Evaluation with fixed small changes |
| [Lean model boundary](docs/lean.md) | What is formalized (needs Lean 4.31.0) |
| [Issue implementation coverage](docs/issue-coverage.md) | Index of files and tests per Issue |
| [Compatibility results](docs/compatibility.md) | Where install and update were checked |
| [Packaging](docs/packaging.md) (EN) | Building the distribution ZIPs, and verifying and installing the OpenCode ZIP |
| [Release versioning](docs/release-versioning.md) (EN) | Version numbers and provenance |

## License

Factory is released under the [MIT License](LICENSE).
