---
name: serve
description: Serve a gated factory preview locally for review.
---

# Serve a local review preview

Serve only a preview whose run has passed the required gates. The CLI runs a local, read-only, no-egress container from the verified snapshot and prints a loopback URL. It stays in the foreground while serving.

## Run the CLI

For Claude Code, use the expanded `${CLAUDE_PLUGIN_ROOT}` as the plugin root. For Codex, resolve the absolute path of this loaded `SKILL.md` and use `Path(skill_md).resolve().parents[2]`. Invoke `python3 <plugin-root>/launcher/factory`; do not look for the executable under the target repository. Pass arguments as separate argv items (or quote each shell argument).

The target repository and 32-character run ID are required. Use a saved or user-supplied, approved operator recipe. Do not execute an unapproved recipe. If none exists, ask for one; you may draft one only if the user explicitly asks, and must get approval before using it. Run:

```text
python3 <plugin-root>/launcher/factory serve --repo <target-repository> --run <run-id>
```

Pass `--recipe <path>` only for an approved operator-authored recipe. Pass `--port <0-65535>` only when requested; `0` lets the operating system choose a loopback port. Keep the command in the foreground. Honor any explicit duration or stop condition; otherwise leave it active until the user asks to stop. Stop only the process started for this request. Report the loopback URL and the observed result. If a gate or health check fails, report the diagnostic and do not claim a review environment is ready.
