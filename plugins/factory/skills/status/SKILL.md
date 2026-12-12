---
name: status
description: Show safe status and gate information for a factory run.
---

# Check factory run status

Use the status command for a read-only summary of a known run. It reports the run state, stages, attempts, reviews, checks, branch or commit metadata, and a stop gate when present; it does not expose stage artifacts or issue bodies.

When `acceptance_mapping` is present, report its approval and mapping status together with the bounded requirement ID, criterion ID, and configured acceptance check ID rows. A `proposed` mapping from a blocked specification is not approved. An `unavailable` mapping means the saved evidence did not support a validated ID projection.

When `stop_gate.next_action` is present, report that fixed, bounded instruction and the associated risk status. For `change_risk_coverage_unresolved`, review the listed omission paths and resolve the analysis gap; rollback approval cannot waive missing coverage. For a pending rollback approval, use the stdin command only after the user explicitly authorizes that approval. Never expose freeform state text as a next action.

## Run the CLI

For Claude Code, use the expanded `${CLAUDE_PLUGIN_ROOT}` as the plugin root. For Codex, resolve the absolute path of this loaded `SKILL.md` and use `Path(skill_md).resolve().parents[2]`. Invoke `python3 <plugin-root>/bin/factory`; do not look for the executable under the target repository. Pass arguments as separate argv items (or quote each shell argument).

The target repository and 32-character run ID are required:

```text
python3 <plugin-root>/bin/factory status --repo <target-repository> --run <run-id>
```

Report the returned status and any explicit error. Do not treat missing status fields as proof that an external integration succeeded.

Status may report a pending clarification ID and round, but never question or answer text. View the bounded question with `python3 <plugin-root>/bin/factory clarify show --repo <target-repository> --run <run-id>`. The recommended option is listed first; free text is accepted. Save one answer from stdin, never as a command argument:

```text
cat <private-answer-file> | python3 <plugin-root>/bin/factory clarify answer --repo <target-repository> --run <run-id> --question <question-id>
```

For a scoped self-host run, add the same `--recipe <path> --self-host-grant <absolute-path>` to both commands. Status alone never submits an answer or resumes a stage. Resume the original `start --run --through <target> --allow-model-data` command to continue its authorized target after requirements review, or run only `stage requirements --allow-model-data` when the original request was a single stage.
