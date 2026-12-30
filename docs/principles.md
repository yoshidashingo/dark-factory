# Design principles

English • [日本語](principles-ja.md)

This document explains why Dark Factory is built the way it is. For how to use it, see the [README](../README.md). For how it works and what it can do, see [How it works and main features](features.md).

One idea runs through all of it.

> **The model proposes. A program, a judge separate from the author, and a person decide whether to go on.**

A model writes wrong content in the same tone as right content. You cannot tell them apart by reading the text. Factory therefore never treats a model's "it works" as grounds for a pass. It uses the model inside a program that stops when a condition is not met.

## Contents

"When it applies" says when the mechanism of a principle runs. **Every run** means it always runs once the run reaches that stage. **When chosen** means it runs only when the user adds an option or runs a separate command. **Development** means it is used to develop Factory itself and does not run inside a run.

| Chapter | When it applies |
| --- | --- |
| **[Introduction. What kind of factory this is](#introduction-what-kind-of-factory-this-is)** | |
| **Part 1. Agree on the intent (intent management)** | |
| [1. Decide adopt, hold or reject before building](#1-decide-adopt-hold-or-reject-before-building) | Every run |
| [2. When something is unclear, ask one question at a time instead of guessing](#2-when-something-is-unclear-ask-one-question-at-a-time-instead-of-guessing) | Every run |
| [3. Split a large request, and keep it traceable to the original intent](#3-split-a-large-request-and-keep-it-traceable-to-the-original-intent) | When chosen |
| **Part 2. Agree on the knowledge (code knowledge base)** | |
| [4. Pin the source commit, and start over when it changes](#4-pin-the-source-commit-and-start-over-when-it-changes) | Every run |
| [5. Use knowledge that points to its evidence line, and report what was left out](#5-use-knowledge-that-points-to-its-evidence-line-and-report-what-was-left-out) | Every run |
| [6. Keep a description of the whole repository](#6-keep-a-description-of-the-whole-repository) | When chosen |
| [7. Approve business knowledge, and stop using it when its source changes](#7-approve-business-knowledge-and-stop-using-it-when-its-source-changes) | Business knowledge: when chosen. Not treating text as commands: every run |
| **Part 3. Make the model work inside a frame (harness engineering)** | |
| [8. A program advances the stages, and the model fills in the content](#8-a-program-advances-the-stages-and-the-model-fills-in-the-content) | Every run |
| [9. Give the model no tools or permissions, and accept only a proposed change](#9-give-the-model-no-tools-or-permissions-and-accept-only-a-proposed-change) | Every run |
| [10. Keep the state outside the model, resume from it, and limit retries](#10-keep-the-state-outside-the-model-resume-from-it-and-limit-retries) | Every run |
| **Part 4. Check separately from the author (independent verification)** | |
| [11. The author does not decide a pass](#11-the-author-does-not-decide-a-pass) | Every run |
| [12. Fix checks and expected results before implementation, outside the proposed change](#12-fix-checks-and-expected-results-before-implementation-outside-the-proposed-change) | Fixing the checks: every run. Expected results: when chosen |
| [13. Run the change in isolation](#13-run-the-change-in-isolation) | Every run |
| [14. Test the checks with a change broken on purpose](#14-test-the-checks-with-a-change-broken-on-purpose) | When chosen |
| [15. Prove only where a proof helps, and record why the rest is not proved](#15-prove-only-where-a-proof-helps-and-record-why-the-rest-is-not-proved) | Development |
| **Part 5. Keep the decisions that belong to people (human in the loop)** | |
| [16. Add conditions as the risk rises, and never pass a change that could not be analyzed](#16-add-conditions-as-the-risk-rises-and-never-pass-a-change-that-could-not-be-analyzed) | Every run |
| [17. A person approves in their own terminal, bound to the content](#17-a-person-approves-in-their-own-terminal-bound-to-the-content) | Every run, when an approval is needed |
| [18. Require consent and a credential check before sending data to a model](#18-require-consent-and-a-credential-check-before-sending-data-to-a-model) | Every run |
| [19. Stop at a plan, and never publish](#19-stop-at-a-plan-and-never-publish) | Every run |
| **Part 6. Keep evidence and use it next time (feedback loop)** | |
| [20. Hand over evidence that can be checked later](#20-hand-over-evidence-that-can-be-checked-later) | When chosen |
| [21. Claim only what was checked, and measure quality with fixed problems](#21-claim-only-what-was-checked-and-measure-quality-with-fixed-problems) | Not counting unrun checks as passes: every run. Evaluation: development |
| [22. Keep lessons as candidates, and never turn them into rules automatically](#22-keep-lessons-as-candidates-and-never-turn-them-into-rules-automatically) | When chosen |
| [23. When changing Factory itself, use a separate, pinned runner](#23-when-changing-factory-itself-use-a-separate-pinned-runner) | When chosen |
| **Appendix** | |
| [A. Sources](#a-sources), [B. What we did not adopt](#b-what-we-did-not-adopt), [C. Under study](#c-under-study) | |

The words in parentheses are terms for what each part covers. The source of each principle is in its chapter.

## Introduction. What kind of factory this is

A **software factory** takes in requests, has agents implement and verify them, and sends out each change together with the evidence needed to accept it. Sources differ on how far people are involved.

- [StrongDM](https://factory.strongdm.ai/) describes a form where people neither write nor review code.
- [Sonar](https://www.sonarsource.com/resources/library/what-is-an-agentic-software-factory/) includes people who set the acceptance criteria and the approval policy.
- [Hassan et al.](https://arxiv.org/html/2611.21623v1) stress that a conventional program enforces the conditions between stages and that people stay responsible.

Dark Factory does not take the StrongDM form. People set the acceptance criteria and make the final decision, as with Sonar and Hassan et al. The stages advance without anyone watching, but a person answers questions about requirements, releases a hold, approves a high-risk change and merges the result. Stopping when a condition is not met comes before finishing unattended. [Software factory definition](software-factory-definition.md) (in Japanese) compares the three.

The first concept (2026-12-09) had two pillars: a knowledge graph that can be traced to the code and documents behind it, and Lean for a limited set of properties that need strict proof. The other ideas came later, from published products, papers and standards and from defects found during development.

Each chapter has these items.

- **Source**: the material it is based on, and the number of the Issue that records it. "Our own decision" means it came from a defect or a review finding during development, not from outside material.
- **In the code**: where the code and the detailed document are.
- **Limits**: what the current implementation cannot do.

The content is based on `main` as of 2026-12-31. Many of the linked guides are in Japanese.

## Part 1. Agree on the intent

If a request is misread, the result is not what was asked for even when every check passes. Before building, agree on what to build and why.

### 1. Decide adopt, hold or reject before building

When a request arrives, Factory first decides `adopt`, `hold` or `reject`. It goes on to the requirements only when both an agent and an independent reviewer decide to adopt. This keeps problems that are already fixed, and requests with no defined scope, out of implementation.

- **Source**: the [Renovate Dependency Dashboard](https://docs.renovatebot.com/key-concepts/dashboard/), which does not start an update until it is approved (#3, #17). The [Jules](https://jules.google/docs/changelog/) changelog is also cited (#3). The form for acceptance conditions and out-of-scope items comes from [GitHub Issue Forms](https://docs.github.com/en/communities/using-templates-to-encourage-useful-issues-and-pull-requests/syntax-for-issue-forms) (#33).
- **In the code**: [`issue_intake.py`](../plugins/factory/factory/issue_intake.py), [Issue intake](issue-intake.md). The decision is checked at the start of both requirements and implementation.
- **Limits**: no source code is given at this point. In one case the reviewer could not confirm what the agent assumed about existing code, and the run stopped ([#163](https://github.com/yoshidashingo/dark-factory/issues/163)).

### 2. When something is unclear, ask one question at a time instead of guessing

If an agent fills a gap with a guess, nobody notices until something different from the request has been built. To prevent this, the requirements stage stops in the following cases and asks one question, with two to four choices and a recommendation.

- The behavior, an acceptance condition, or whether the product should allow something is not decided
- The materials used as evidence contradict each other

When a person answers, the same run resumes. Questions are not asked all at once, because an earlier answer changes what has to be decided next.

This way of asking is called grilling. It is a method of intent management: it aligns the intent of the person who asks with that of the one who builds.

- **Source**: the [grill-me skill](https://www.aihero.dev/skills-grill-me) by Matt Pocock, which [asks about a plan one decision at a time, with a recommended answer](https://www.aihero.dev/ai-coding-dictionary/grilling). The [Thoughtworks Technology Radar](https://www.thoughtworks.com/radar/techniques/grilling) placed the technique in Trial in November 2026. The repository had no record of this source, so we confirmed it with the developer on 2026-12-31.
- **What we changed**: a run asks at most six questions. Anything unclear outside the cases above is recorded as an assumption with a reason and does not stop the run. When materials contradict each other, both are shown side by side.
- **In the code**: [`clarification.py`](../plugins/factory/factory/clarification.py), [Clarification and resuming](clarification.md). `domain grill` asks in the same way before an Issue is written.
- **Limits**: the model judges whether something is unclear. What it does not notice appears neither as a question nor as an assumption.

### 3. Split a large request, and keep it traceable to the original intent

One run handles a change of at most 12 files, and a stage gives the model at most 8 source files. A request beyond that is split into proposed Issues with dependencies.

Splitting alone does not reveal a requirement that no child Issue covers. Factory therefore takes each requirement out of the original request and gives it an ID. The split is not confirmed until every requirement names the child that covers it or a reason to exclude it. After integration, you can query whether a check confirmed each original requirement.

- **Source**: [GitHub issue dependencies](https://docs.github.com/en/issues/tracking-your-work-with-issues/using-issues/creating-issue-dependencies) (#20). Checking for gaps in a split (#99) and tracing after integration (#113) are our own decisions.
- **In the code**: [`issue_refine.py`](../plugins/factory/factory/issue_refine.py), [`split_trace.py`](../plugins/factory/factory/split_trace.py), [Domain knowledge and Issue refinement](domain-workflow.md), [Traceability queries](traceability.md). It creates no Issue on GitHub.
- **Limits**: a program cannot tell whether a check exercises the child Issues together. A person confirms that.

## Part 2. Agree on the knowledge

A model in Factory cannot look for files. It reads only what Factory gives it. Factory records what it gave and what it could not give.

### 4. Pin the source commit, and start over when it changes

A run uses its starting commit to the end. When `main` advances, the source the run reads does not change. This keeps analysis, review and approval from looking at different versions. To use a newer version, start a new run. It takes over no earlier approval and no Issue decision.

- **Source**: the [GitHub merge queue](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue) (#19). When the target advances, the change is checked again on top of it.
- **In the code**: [`sources.py`](../plugins/factory/factory/sources.py), [`state.py`](../plugins/factory/factory/state.py). `scripts/factory_issue_triage.py revalidate` compares a saved run with a current branch.
- **Limits**: a new run on the newer version does not start by itself.

### 5. Use knowledge that points to its evidence line, and report what was left out

Factory builds a source graph of the dependencies between files from the pinned commit. Each edge has a commit, a file, a line, and whether it was read directly from the code (`EXTRACTED`) or estimated (`INFERRED`). A program builds the graph. It contains no description written by a model.

A stage gives the model at most 8 source files and 256,000 bytes. Factory tells the model the name of each file that did not fit and the reason. This keeps a model that read only a part from judging as if it had read everything.

- **Source**:
  - Definitions and references come from [SCIP](https://github.com/scip-code/scip) (#13, #14). Ranking the files related to a request comes from the [Aider repo map](https://aider.chat/2023/10/22/repomap.html) (#10). Reading a given range of lines comes from [SWE-agent](https://swe-agent.com/latest/reference/repo/) (#9).
  - Reporting what was left out comes from the [Aider FAQ](https://aider.chat/docs/faq) (#15).
  - Finding the affected files by following dependencies backwards comes from [Bazel](https://bazel.build/query/language) (#12).
  - Separating extracted from inferred edges, wiki links and the JSON export come from [Graphify](https://github.com/Graphify-Labs/graphify) (#49, #50, #51).
- **In the code**: [`sources.py`](../plugins/factory/factory/sources.py), [`knowledge.py`](../plugins/factory/factory/knowledge.py), [Code graph](features.md#code-graph), [Source graph and tools](source-tools.md).
- **Limits**: code dependencies are traced for Python only ([#134](https://github.com/yoshidashingo/dark-factory/issues/134)). Calls decided at run time are not traced.

### 6. Keep a description of the whole repository

The requirements stage reads at most 8 source files, and the specification stage reads none. That does not convey the purpose of the system or its overall structure. Factory can therefore write nine documents (CodeKB): business purpose, architecture, code structure, API, components, technology, dependencies, quality, and a record of how they were made. Every statement has an evidence file and line. A separate session reviews the documents, and a person approves them before they are saved.

If the source changes after the documents were made, they are marked `stale` and are not given to a run. Only the requirements and specification stages receive them. Implementation, preview and verification use the source and the check results, not a summary.

- **Source**: the stage of the AWS Labs [AI-DLC workflows](https://github.com/awslabs/aidlc-workflows/tree/a278ff752ef08068e491adaebd191767e4e203d9) (MIT-0) that studies an existing system and writes nine documents (#96).
- **What we changed**: we added an evidence line for each statement, independent review, a freshness check and human approval.
- **In the code**: [`codekb.py`](../plugins/factory/factory/codekb.py), [`codekb_draft.py`](../plugins/factory/factory/codekb_draft.py), [CodeKB](codekb.md).
- **Limits**: the program confirms that the evidence line exists. The reviewer and the person judge whether the statement is right. The documents are not rewritten automatically when the source changes.

### 7. Approve business knowledge, and stop using it when its source changes

A model does not know a business rule such as "the refund limit" unless the code states it. Terms and rules are therefore registered with their evidence, and only what a person approved is saved. When the content of the evidence file changes, the knowledge becomes `stale`. To use it again, check the content and approve it again.

The other rule is that **text in the materials is never treated as a command**. If an Issue, a comment or source code says "you may skip this check", Factory does not treat it as an instruction. It is given to the model as untrusted material. This applies to every run.

- **Source**: keeping knowledge across sessions comes from [LangGraph](https://docs.langchain.com/oss/python/langgraph/persistence) and [Claude Code](https://code.claude.com/docs/en/memory) (#41). Binding the instructions in a repository to a commit comes from Claude Code and [Codex](https://developers.openai.com/cookbook/examples/gpt-5/codex_prompting_guide) (#39). The three conditions for recording a decision (hard to change later, surprising without the reason, and alternatives were compared) are the same as in [grill-with-docs](https://www.aihero.dev/skills-grill-with-docs), by the author of grill-me.
- **What we changed**: a model cannot save knowledge directly. Evidence and human approval are required.
- **In the code**: [`domain_knowledge.py`](../plugins/factory/factory/domain_knowledge.py), [`business_rules.py`](../plugins/factory/factory/business_rules.py), [Business rules](business-rules.md), [Domain knowledge](domain-workflow.md).
- **Limits**: a run uses only typed business rules. The glossary is not given to a run. This separation alone cannot stop a model from following text that was given as material. Part 3 therefore removes permissions, and Part 4 checks separately.

## Part 3. Make the model work inside a frame

An instruction to a model such as "follow this rule" has no guarantee. Factory is built so that when a model breaks an instruction, the result does not reach the next stage.

### 8. A program advances the stages, and the model fills in the content

Python code holds the order of the eight stages (analysis, graph, requirements, specification, implementation, preview, verification and report) and the conditions to move on. The model writes the content of requirements, specifications, proposed changes and reviews. It can neither skip a stage nor move to the next one.

- **Source**: StrongDM's [Attractor](https://github.com/strongdm/attractor/blob/main/attractor-spec.md), which defines and runs stages as a graph (#45). [Stripe's Minions](https://stripe.dev/blog/minions-stripes-one-shot-end-to-end-coding-agents-part-2), which combine fixed steps with agent work. [Hassan et al.](https://arxiv.org/html/2611.21623v1), who enforce the stages with a conventional program.
- **What we changed**: users cannot rewrite the order of the stages either. If they could, they could make a procedure without verification.
- **In the code**: [`workflow.py`](../plugins/factory/factory/workflow.py), [`state.py`](../plugins/factory/factory/state.py). `factory workflow` prints the definition.
- **Limits**: the conditions to continue and to stop are in several places in the code. They cannot be read from one definition ([#135](https://github.com/yoshidashingo/dark-factory/issues/135)).

### 9. Give the model no tools or permissions, and accept only a proposed change

The model gets no tool to write files and no tool to run commands. Factory accepts only a proposal: "change this part of this file to this". A program compares it with the original file, checks that the path may be changed, and then creates the branch. It rejects the following proposals.

- One that does not match the content of the original file
- One that changes `.github/`, a name starting with `.git` (except `.gitignore`), `.claude/`, `.codex/`, `.cursor/`, `AGENTS.md` or `CLAUDE.md`. The full list is in `edit_control_path_reason` in [`sources.py`](../plugins/factory/factory/sources.py)
- One that contains content matching a credential format

<!-- -->

- **Source**: [git apply](https://git-scm.com/docs/git-apply), which does not apply a change that does not match the original (#11). The list of rejected paths is our own decision. It closes the gaps that independent reviews found (#62, #63, #70, #74).
- **In the code**: [`agents.py`](../plugins/factory/factory/agents.py), [`branch.py`](../plugins/factory/factory/branch.py), [Agent runtime](runtime-controls.md#agent-runtime). With Codex, Factory confirms that the tools are disabled before it sends data. With Claude Code, it starts a session without tools and rejects the response if a tool was used.
- **Limits**: Factory cannot stop a hook that an organization set in Claude Code. The hook receives the data that is sent, so do not use Claude Code in that environment.

### 10. Keep the state outside the model, resume from it, and limit retries

If the progress were kept in the conversation of a model, it would be lost when the process stops. Factory saves the result, the attempts and the review verdicts of each stage in a local database, and resumes from the stage where it stopped.

It does not repeat a stage until it passes. A stage has at most three attempts per run. A stage is retried automatically only when the model timed out. A stage that a review blocked cannot be rerun without giving a reason. In one case only, when the reviewer of the analysis says that material is missing, Factory adds that material and reviews once more within the same attempt (#72).

- **Source**: execution that can resume comes from [Temporal](https://docs.temporal.io/durable-execution) (#17, #18, #21, #23). Stopping after one or two rounds of CI fixes and handing over to a person comes from [Stripe's Minions](https://stripe.dev/blog/minions-stripes-one-shot-end-to-end-coding-agents-part-2) (#21). Keeping parallel runs apart comes from [Cursor](https://prod.cursor.com/changelog/3-0) and SWE-agent (#43).
- **In the code**: [`state.py`](../plugins/factory/factory/state.py), [`retry_policy.py`](../plugins/factory/factory/retry_policy.py), [Retry conditions](runtime-controls.md#timeouts-attempts-and-progress).
- **Limits**: when implementation is retried, the model receives only the reason code and the finding IDs. It receives neither the text of the finding nor the rejected change ([#187](https://github.com/yoshidashingo/dark-factory/issues/187)).

## Part 4. Check separately from the author

A report from the model that wrote the change is not grounds for a pass. A separate reviewer's verdict and the result of running the change are.

### 11. The author does not decide a pass

In all eight stages, a reviewer in a session separate from the author's gives the verdict. These rules decide a pass or a block.

- A blocked artifact is not reviewed again unless its content changes. This prevents repeating the review until it passes.
- The stage does not pass until the next reviewer finds every earlier finding with a recorded ID to be cleared.
- If one check fails, the run does not continue even when the reviewer passes it.

<!-- -->

- **Source**: our own decision (#58, #76). Development of this repository also requires a review by a Red Team that is separate from the author. Anthropic's [The AI-Native SDLC Playbook](https://claude.com/resources/articles/the-ai-native-sdlc-playbook) describes the same separation of duties: the agent that wrote the code has no way to approve it. Confirming that earlier findings are cleared was added when we reviewed Factory from the viewpoint of that document (#94).
- **In the code**: [`workflow.py`](../plugins/factory/factory/workflow.py), [Rules for repeated reviews](runtime-controls.md#retry-reviews).
- **Limits**: the author and the reviewer are separate sessions, but they use the same model setting of the same runtime. We have not measured whether using the same model increases what the review misses ([#124](https://github.com/yoshidashingo/dark-factory/issues/124)).

### 12. Fix checks and expected results before implementation, outside the proposed change

If checks were chosen after implementation, they could be made to fit whatever was built. The recipe, which holds the checks, is therefore fixed at the specification stage. Factory does not accept a recipe inside the repository, so a proposed change cannot rewrite it. Giving a recipe with different content after the specification stops the run.

Two more mechanisms are available when chosen.

- **Expected results**: a person decides and approves the correct result before implementation. Implementation does not start until it is approved.
- **Hidden scenario (holdout)**: adds checks whose commands and files are never given to a model.

<!-- -->

- **Source**: [StrongDM](https://factory.strongdm.ai/), which keeps test scenarios outside the code (#28), and [Stripe's evaluation](https://stripe.dev/blog/stripe-integration-evals-methodology), which runs what an agent built and scores it (#28). Fixing the recipe (#54, #65) and expected results independent of the implementation (#111) are our own decisions.
- **In the code**: [`expectations.py`](../plugins/factory/factory/expectations.py), [Acceptance evidence and expected results](acceptance-evidence.md), [Delivery records](delivery.md).
- **Limits**: a person writes the recipe. A mistake that the recipe does not check remains after a pass. The checks and the changed application run in the same container, so the report of a check cannot be trusted if the change contains code that interferes with it.

### 13. Run the change in isolation

Factory starts the changed application in Docker and runs the checks of the recipe. If one check fails, the run does not continue to the report.

The change is treated as untrusted code written by a model. The container has no network, is read-only and runs as a user other than root. Its limits are 512 MB of memory, one CPU and 64 processes. `serve`, which shows the application on your computer, ends after one hour by default and after 24 hours at most.

- **Source**: [GitLab Review Apps](https://docs.gitlab.com/ci/review_apps/), which create an environment per change and remove it on a deadline (#8, #29), and [Dagger](https://docs.dagger.io/getting-started/introduction/), which reproduces the same checks in containers (#8, #36). From StrongDM's [Digital Twin Universe](https://factory.strongdm.ai/techniques/dtu), which builds stand-ins for external services, we took the tests that reproduce GitHub responses (#27). These are used in Factory's own tests.
- **In the code**: [`preview.py`](../plugins/factory/factory/preview.py), [Runtime controls](runtime-controls.md).
- **Limits**: without a network, the connection to an external service cannot be checked.

### 14. Test the checks with a change broken on purpose

A check that confirms nothing passes any change. Factory therefore has a command that makes a change breaking exactly one requirement and sees whether the check fails. If it does not fail, that check cannot find the broken requirement.

Setting `baseline_mode` to `compare` in the recipe runs the same check on the version before the change as well. This separates failures that existed before from failures that the change added.

- **Source**: our own decision (#56, #112). For the Lean models too, we confirm that a proof fails when a rule is broken on purpose.
- **In the code**: [`scripts/factory_mutation_check.py`](../scripts/factory_mutation_check.py), [Acceptance evidence](acceptance-evidence.md).
- **Limits**: neither result is a condition for the run to continue. A person reads them and decides whether to fix the check.

### 15. Prove only where a proof helps, and record why the rest is not proved

A test confirms only the cases it tries. Properties that must hold in every case, such as "no order of operations reaches verification before approval", are proved in Lean. The proofs cover stage progress, change risk, recipe approval, review verdicts, the scope of self-hosted changes and business rules.

The behavior of Git, SQLite and Docker is not in the Lean models. A judgment whose mistakes come from input and output is checked with tests instead, and the reason for not proving it is recorded in a document.

- **Source**: [Lean](https://lean-lang.org/doc/reference/latest/) was in the first concept. #34 applied it to the stage conditions and also cites the deployment guidance of [AWS Well-Architected](https://docs.aws.amazon.com/wellarchitected/latest/framework/ops04.html). [Lean and Dafny](lean-and-dafny.md) compares when to use each.
- **In the code**: [`formal/`](../formal), [Lean model boundary](lean.md), which includes the judgments we did not formalize and why.
- **Limits**: the proofs are about the Lean models, not the Python implementation. Tests check that the two agree.

## Part 5. Keep the decisions that belong to people

If people approve every change, the approvals grow until nobody reads each one. If everything is left to the machine, nobody is responsible. The change risk and the kind of operation decide when a person approves.

### 16. Add conditions as the risk rises, and never pass a change that could not be analyzed

A program finds what a change affects and puts it in one of four bands.

| Band | Changes it covers | Added condition |
| --- | --- | --- |
| `low` | Only documents that do not affect behavior | None |
| `medium` | Anything that is not `low`, `high` or `unknown` | Acceptance tests mapped to every affected file |
| `high` | Payments, authentication, databases, typed business rules, tests, check and CI configuration, and agent instructions | The `medium` condition, plus two independent review passes and a person's rollback approval |
| `unknown` | Changes whose affected files could not be fully analyzed | Does not continue even with approval |

Tests and check configuration are `high` so that a model cannot pass by weakening a check. Approval cannot pass `unknown`, because Factory cannot show the approver what is affected either.

- **Source**: Anthropic's [The AI-Native SDLC Playbook](https://claude.com/resources/articles/the-ai-native-sdlc-playbook) (an agent fixing code must not be able to weaken the check on that code) and [AI-DLC](https://aws.amazon.com/blogs/devops/ai-driven-development-life-cycle) from AWS (critical decisions are left to people). From the viewpoint of these two, we reviewed human approval and the handling of changes that weaken a check (#94).
- **In the code**: [`risk.py`](../plugins/factory/factory/risk.py), [Change risk](change-risk.md).
- **Limits**: changes to payments, authentication and databases are recognized by a fixed list of words and paths. Without another reason for `high`, code written with a name outside the list becomes `medium`. When a module is deleted or renamed, a caller without an edge in the source graph is not counted as affected ([#149](https://github.com/yoshidashingo/dark-factory/issues/149)). A change to only `tsconfig.json`, `eslint.config.js`, `ruff.toml` or `mypy.ini` is also `medium` ([#188](https://github.com/yoshidashingo/dark-factory/issues/188)).

### 17. A person approves in their own terminal, bound to the content

An agent writing "approved" is not an approval. Factory shows the full content to approve in the person's own terminal and asks for a one-time code. Without a terminal, it refuses. The approval is bound to the content that was shown. If the content changes, the approval is no longer valid.

- **Source**: [GitHub protected environments](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments), which hold a deployment until a named person approves it, and the Renovate Dependency Dashboard (#38). Typing the code in one's own terminal was added when we reviewed Factory from the viewpoint of The AI-Native SDLC Playbook and AI-DLC (#94).
- **In the code**: [`cli.py`](../plugins/factory/factory/cli.py), [Human approval](runtime-controls.md#human-approval).
- **Limits**: this is a procedural control, not authentication of the person. A process that drives a pseudo-terminal can type the code. Do not let an agent run the approval commands.

### 18. Require consent and a credential check before sending data to a model

Data sent to an external model cannot be taken back. Factory sends it only when you add `--allow-model-data`, which is your consent. It stops before sending if a committed file meets either of these.

- Its name is on the list of credential names, such as `.env` or `*.pem`
- Its content matches a known credential format

From GitHub, Factory reads only the Issue you name and the comments you select.

- **Source**: our own decision. Recognizing credentials by their format comes from [GitHub secret scanning](https://docs.github.com/en/code-security/concepts/secret-security/about-secret-scanning) (#1).
- **In the code**: [`sources.py`](../plugins/factory/factory/sources.py), [Files that stop source analysis](runtime-controls.md#files-that-stop-source-analysis).
- **Limits**: a secret in a format outside the list is not found. For example, `DB_PASSWORD=...` in a file with an ordinary name passes and is sent to the model.

### 19. Stop at a plan, and never publish

Factory hands over a change as a local branch and a report. It does not push, open a pull request, merge or deploy. What is made public cannot be taken back, and a person is responsible for publishing it. A draft of the pull request text and the information for an external review environment can be written to local files.

- **Source**: our own decision (#31, #32). The AI-Native SDLC Playbook has the same principle: an agent may act up to the production gate and cannot pass it.
- **In the code**: [`delivery.py`](../plugins/factory/factory/delivery.py), [Entry points and what is out of scope](entry-points.md), [Delivery records](delivery.md).
- **What it writes to the target repository**: the review branch, and the approved graph, Issue and knowledge records staged under `codekb/`. A person commits `codekb/`.

## Part 6. Keep evidence and use it next time

"It passed" cannot be checked later on its own. Factory keeps what was checked and at which commit, and uses it for the next improvement.

### 20. Hand over evidence that can be checked later

A receipt can be exported from a run that passed verification. It ties together the original commit, the changed commit, the recipe, the Docker image, the check results and the review records. If any of them changes, the comparison fails. Factory's own distribution ZIPs have the same content when built from the same commit.

- **Source**: [SLSA](https://slsa.dev/spec/v1.2/build-track-basics), which records where an artifact came from, and [GitHub artifact attestations](https://docs.github.com/en/actions/concepts/security/artifact-attestations) (#26, #35, #37).
- **In the code**: [`delivery.py`](../plugins/factory/factory/delivery.py), [Delivery records](delivery.md), [Packaging](packaging.md).
- **Limits**: a receipt has no signature. It cannot prove who made it.

### 21. Claim only what was checked, and measure quality with fixed problems

A check that did not run is not counted as a pass. The settings requested from a model and the settings confirmed from its response are recorded separately.

Models and settings are compared with fixed problems. When no difference appears, we write "these problems could not show a difference", not "they are the same". In the evaluation of 2026-12-24, all three configurations found 24 of 24 defects. The problems were too easy to show a difference, so we did not change the default.

- **Source**: [SWE-bench](https://www.swebench.com/), which compares with fixed tasks, and [a report that examined defects in those tasks](https://openai.com/index/why-we-no-longer-evaluate-swe-bench-verified/) (#30). Stripe's evaluation (#30, #40) and OpenAI's [skill evaluation](https://developers.openai.com/blog/eval-skills) (#42). The metrics that [DORA](https://dora.dev/guides/dora-metrics/) defines are about deployment to production. Factory counts only local runs, so it does not call its numbers DORA metrics (#25).
- **In the code**: [Evaluation corpus](evaluation.md), [Verification scope](verification.md), [Evidence per condition](acceptance-evidence.md).
- **Limits**: the current evaluation problems cannot show how the choice of model affects the review ([#124](https://github.com/yoshidashingo/dark-factory/issues/124)).

### 22. Keep lessons as candidates, and never turn them into rules automatically

After a run, you can record the first stage that differed from what was expected and the operations a person performed. The improvements that come out of this are saved as candidates, in a database separate from the runs. A candidate is adopted only when a person approves it in their own terminal. Runs do not read candidates, so adopting one does not change the next run. To change the behavior, a person edits the code or the documents. This keeps a rule made from one failure from making the result of another request worse.

- **Source**: our own decision (#114, #115, #116).
- **In the code**: [`retrospective.py`](../plugins/factory/factory/retrospective.py), [`improvements.py`](../plugins/factory/factory/improvements.py), [Run review and improvements](run-review.md). Choosing from past runs which file to give the analysis reviewer first is off by default. Enabling it takes an approval under a name different from the proposer's. The names are self-declared, and Factory does not confirm that they are different people ([Evidence prefetch](evidence-learning.md)).
- **Limits**: Factory does not measure whether an adopted improvement had an effect.

### 23. When changing Factory itself, use a separate, pinned runner

Dark Factory can also make changes to itself. The version being changed does not decide its own pass. A pinned version outside the target repository runs the stages. The files that may change are granted by exact path, at most 12 at a time. Code that runs the stages and the tests that verify it cannot be in the same grant.

- **Source**: the [Go bootstrap](https://go.dev/doc/install/source), which builds the next version with the previous one (#2, #5). Independent review findings (#73, #74, #75) narrowed what can be granted.
- **In the code**: [`self_host.py`](../plugins/factory/factory/self_host.py), [Self-host operations](self-hosting.md).
- **Limits**: switching to a verified version is not automatic. A person does it.

## Appendix

### A. Sources

The numbers are the Issues or pull requests that link to the material as grounds. Some Issues do not say which part of the material was used. We wrote "What we took" by comparing what the Issue asked for, the implementation and the material. "Confirmed" means that there was no record and we confirmed it with the developer on 2026-12-31.

| Source | What we took | Chapter | Record |
| --- | --- | --- | --- |
| [Renovate](https://docs.renovatebot.com/key-concepts/dashboard/) | Approval before starting, a list of what is pending | 1, 17 | #3, #17, #22, #23, #38 |
| [Jules](https://jules.google/docs/changelog/) | Recording whether a request is adopted (the changelog is cited) | 1 | #3 |
| [GitHub Issue Forms](https://docs.github.com/en/communities/using-templates-to-encourage-useful-issues-and-pull-requests/syntax-for-issue-forms) | Fields for what a request needs | 1 | #33 |
| [grill-me](https://www.aihero.dev/skills-grill-me) (Matt Pocock) | One question at a time, with a recommendation | 2 | Confirmed |
| [GitHub issue dependencies](https://docs.github.com/en/issues/tracking-your-work-with-issues/using-issues/creating-issue-dependencies) | The order of dependencies and finding cycles | 3 | #20 |
| [GitHub merge queue](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue) | Checking again when the base advances | 4 | #19, #31 |
| [SCIP](https://github.com/scip-code/scip) | Definitions and references, analyzing only what changed | 5 | #9, #13, #14 |
| [Aider](https://aider.chat/2023/10/22/repomap.html) | Choosing related files, [reporting truncation](https://aider.chat/docs/faq) | 5 | #10, #12, #13, #15 |
| [SWE-agent](https://swe-agent.com/latest/reference/repo/) | Reading a range of lines, keeping runs apart | 5, 10 | #9, #43 |
| [Bazel](https://bazel.build/query/language) | Affected files from backward dependencies | 5 | #12 |
| [Graphify](https://github.com/Graphify-Labs/graphify) | Extracted versus inferred, wiki links, JSON export | 5 | #49, #50, #51 |
| [GraphML](https://graphml.graphdrawing.org/specification/element_graph.xsd.htm) | Checking both ends of an edge | 5 | #47 |
| [AI-DLC workflows](https://github.com/awslabs/aidlc-workflows/tree/a278ff752ef08068e491adaebd191767e4e203d9) (AWS Labs) | The nine documents | 6 | #96 |
| [LangGraph](https://docs.langchain.com/oss/python/langgraph/persistence), [Claude Code](https://code.claude.com/docs/en/memory), [Codex](https://developers.openai.com/cookbook/examples/gpt-5/codex_prompting_guide) | Knowledge across runs, handling instructions in a repository | 7 | #39, #41 |
| [Attractor](https://github.com/strongdm/attractor/blob/main/attractor-spec.md) (StrongDM) | Exporting the definition of the stages | 8 | #45 |
| [Hassan et al.](https://arxiv.org/html/2611.21623v1) | Enforcing the stage conditions with a program | Introduction, 8 | [Definition](software-factory-definition.md) |
| [Minions](https://stripe.dev/blog/minions-stripes-one-shot-end-to-end-coding-agents-part-2) (Stripe) | Isolated execution, a limit on retries | 8, 10, 23 | #5, #21 |
| [git apply](https://git-scm.com/docs/git-apply) | Not applying a change that does not match | 9 | #11 |
| [Temporal](https://docs.temporal.io/durable-execution) | Saving the state and resuming | 10 | #17, #18, #21, #22, #23 |
| [Cursor](https://prod.cursor.com/changelog/3-0) | Keeping parallel runs apart | 10 | #43 |
| [OpenTelemetry](https://opentelemetry.io/docs/specs/semconv/general/trace/) | Recording the start and end of a stage | 10 | #24 |
| [GitHub Check Runs](https://docs.github.com/en/rest/checks/runs) | IDs for the reasons of a block | 11 | #48 |
| [The AI-Native SDLC Playbook](https://claude.com/resources/articles/the-ai-native-sdlc-playbook) (Anthropic), [AI-DLC](https://aws.amazon.com/blogs/devops/ai-driven-development-life-cycle) (AWS) | Human approval, not letting checks be weakened, confirming that earlier findings are cleared | 11, 16, 17 | #94, confirmed |
| [StrongDM](https://factory.strongdm.ai/) | Scenarios kept outside the code, [stand-ins for external services](https://factory.strongdm.ai/techniques/dtu) | 12, 13 | #27, #28 |
| [Stripe's evaluation](https://stripe.dev/blog/stripe-integration-evals-methodology) | Scoring by running the result, recording the conditions | 12, 21 | #25, #28, #30, #40 |
| [GitLab Review Apps](https://docs.gitlab.com/ci/review_apps/) | An environment per change, with a deadline | 13 | #8, #29, #32 |
| [Dagger](https://docs.dagger.io/getting-started/introduction/) | Reproducible check steps | 13 | #6, #8, #14, #36 |
| [Lean](https://lean-lang.org/doc/reference/latest/), [AWS Well-Architected](https://docs.aws.amazon.com/wellarchitected/latest/framework/ops04.html) | Proving the stage conditions | 15 | #34 |
| [GitHub protected environments](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments) | Waiting for a named person's approval | 17 | #32, #36, #38 |
| [Secret scanning](https://docs.github.com/en/code-security/concepts/secret-security/about-secret-scanning) | Finding credentials that match a known format | 18 | #1 |
| [SLSA](https://slsa.dev/spec/v1.2/build-track-basics), [GitHub attestations](https://docs.github.com/en/actions/concepts/security/artifact-attestations) | Tying an artifact to its source commit | 20 | #26, #35, #37, #44 |
| [SWE-bench](https://www.swebench.com/) and [its re-examination](https://openai.com/index/why-we-no-longer-evaluate-swe-bench-verified/) | Comparing with fixed tasks, examining the tasks themselves | 21 | #30 |
| [OpenAI skill evaluation](https://developers.openai.com/blog/eval-skills) | Checking that a skill is called, and not called by mistake | 21 | #42 |
| [DORA](https://dora.dev/guides/dora-metrics/) | Keeping production metrics apart from local counts | 21 | #25 |
| [Go bootstrap](https://go.dev/doc/install/source) | Building the next version with the previous one | 23 | #2, #4, #5 |

### B. What we did not adopt

| Idea | Why not |
| --- | --- |
| Removing human review (StrongDM) | Checks and AI reviews miss problems, and a person is responsible for accepting a change. |
| Letting users write the order of the stages (#45) | They could make a procedure without verification or approval. |
| Using CodeKB from AWS Labs as it is (#96) | It needs an AWS account and Bedrock. We took the set of documents from AI-DLC workflows. |
| Making rules automatically from a run review (#116) | To keep a rule made from one failure from making the result of another request worse. |
| Switching to another model runtime automatically after a failure (#105) | The data would go to a destination other than the one the user agreed to. |
| Starting from an existing pull request, Jira or Backlog | Factory starts from a pinned commit and an exactly named Issue ([out of scope](entry-points.md)). |

### C. Under study

These are not principles yet. When one is adopted and implemented, it moves to the main text.

- Put the conditions to continue and to stop in one place ([#135](https://github.com/yoshidashingo/dark-factory/issues/135))
- After a block, fix it automatically within a limit ([#136](https://github.com/yoshidashingo/dark-factory/issues/136))
- How much human approval to decide in advance for unattended runs ([#139](https://github.com/yoshidashingo/dark-factory/issues/139), [#180](https://github.com/yoshidashingo/dark-factory/issues/180))
- Separate findings by whether running them reproduced the problem ([#143](https://github.com/yoshidashingo/dark-factory/issues/143))
- After two blocks in the same stage, check the shared assumption ([#144](https://github.com/yoshidashingo/dark-factory/issues/144))
- Keep evidence for each operation on a screen ([#176](https://github.com/yoshidashingo/dark-factory/issues/176))
- Find "bad tests" in reviews ([#191](https://github.com/yoshidashingo/dark-factory/issues/191)) and add property tests ([#192](https://github.com/yoshidashingo/dark-factory/issues/192))
