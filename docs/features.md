# How it works and main features

English • [日本語](features-ja.md)

This page explains how Factory works overall, the code graph and CodeKB. For everyday use, see the [README](../README.md). For the reasons behind the design, see the [design principles](principles.md).

Run every command from the factory clone, and point `--repo` at the application.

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
| `analyze` | Program | The pinned commit | File excerpts and path checks | No file whose name or content matches the credential check |
| `graph` | Program | `analyze` result | Source graph | |
| `requirements` | Model | Issue, analysis, graph | Requirements (`REQ-001` and so on), or a question (at most 24 requirements) | A bound Issue with an `adopt` decision |
| `spec` | Model | Requirements, the recipe's checks | Specification and acceptance criteria (at most 40 criteria) | |
| `implement` | Model | Requirements, spec, source | Proposed edits and a change-risk assessment | The same recipe as for `spec` |
| `preview` | Program | Edits, recipe | Review branch and a start-up check in Docker | A recipe; a person's rollback approval for high risk. `unknown` risk stops here even with approval |
| `verify` | Program | Preview, recipe | Check results | Every configured check passes |
| `report` | Program | The saved run, recipe | `report.md` | The same recipe as for preview; rollback approval for high risk |

`factory workflow` prints the stage definitions.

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

- Code in other languages appears as file nodes only, with no dependency edges ([#134](https://github.com/yoshidashingo/factory/issues/134)).
- Python definitions and references come only from files of 4,000 characters or fewer. `import` lines are read from larger files too.
- The limits are 2,000 files, 1 MiB per file, 16 MiB in total and 20,000 edges. Binary files, text that is not UTF-8, symbolic links and submodules are left out. If a file matches the credential check, the run stops at `analyze` before it builds the graph.
- Dynamic calls are not resolved.

`graph query` returns the files whose path or excerpt (first 4,000 characters) contains your term, with their edges. An approved graph is staged as `codekb/graphs/graph.json`. CodeKB is separate: `codekb draft` does not read `graph.json`. See [source graph and tools](source-tools.md).

## CodeKB

CodeKB is a set of nine Markdown documents that explain one repository. Each statement cites a file and line as evidence (a "Nothing found" item records the searched range instead). They are saved under `codekb/docs/`. A normal run never creates them.

### The documents

"Typical use" gives examples. Factory does not restrict how you use the documents.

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
python3 plugins/factory/launcher/factory codekb draft \
  --repo /path/to/application --language en --allow-model-data
python3 plugins/factory/launcher/factory codekb show --repo /path/to/application --draft DRAFT_ID
python3 plugins/factory/launcher/factory codekb save \
  --repo /path/to/application --draft DRAFT_ID --approve DIGEST
```

- A person runs `save` in their own terminal and types a confirmation code at least nine times. Committing is up to you.
- A run reads CodeKB only in `requirements` and `spec`, up to 48,000 bytes, and only documents that are `current` and have an approval record in your clone.
- Source is sent in at most 12 parts of up to 160,000 bytes each. A file that does not fit is recorded as `skimmed` (only part of it was sent) or `unread`. A passing review does not prove that the documents are free of errors.

**Measured time:** one private TypeScript repository with 79 files, using Claude Code and `--parallel 3`, took about 34 model calls and about 3 hours 13 minutes. This was measured once on one repository and does not promise the time for any other repository. `--max-minutes` limits the whole command, and the same command resumes an interrupted draft.

See [CodeKB](codekb.md) (in Japanese).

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

The examples below therefore **only warn**; they do not block commits or merges. Regenerate before a release, not at every commit. Factory ships no hooks, so copy these into your application. Point `FACTORY` (or the older `DARK_FACTORY`) at your Factory clone. Without either, the script looks in `$HOME/factory`, then `$HOME/dark-factory`. It skips a place that has no Factory launcher. If you copied an earlier version of these examples, copy them again together. If no clone is found, nothing is printed. Factory needs Python 3.12 or 3.14 (an older `python3` restarts with an installed `python3.14` or `python3.12`); when the state cannot be checked, the script prints `CodeKB: check_failed`.

<details>
<summary>1. Shared script (used by the other three)</summary>

Save it as `scripts/codekb-status.sh` in your application.

```sh
#!/bin/sh
# scripts/codekb-status.sh: prints one line only when the CodeKB needs attention. Never fails.
for root in "${FACTORY:-}" "${DARK_FACTORY:-}" "$HOME/factory" "$HOME/dark-factory"; do
  factory="$root/plugins/factory/launcher/factory"
  [ -f "$factory" ] || factory="$root/plugins/factory/bin/factory"  # 0.18.7 and earlier
  [ -n "$root" ] && [ -f "$factory" ] && break
done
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

It calls no model and uses no credentials. A failed check never fails the pull request check. Expect a warning on almost every pull request that changes source. The Factory version is pinned by tag.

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
          git clone --depth 1 --branch v0.18.7 \
            https://github.com/yoshidashingo/factory.git "$RUNNER_TEMP/factory" ||
            { echo "::warning::CodeKB: check_failed"; exit 0; }
          message="$(FACTORY="$RUNNER_TEMP/factory" sh scripts/codekb-status.sh .)" ||
            message="CodeKB: check_failed"
          if [ -n "$message" ]; then echo "::warning::$message"; fi
```

</details>
