# Packaging

`scripts/package_factory.py` creates deterministic target archives from committed Git blobs. Both ZIPs include every `docs/*.md` guide linked by `README.md`, every Lean root declared in `formal/lakefile.toml`, the Lean toolchain and project file, and the static support files used by `tests/test_lean.py`. They also include the same committed `factory` Python package, portable `bin/factory` launcher, and eight skills. Each archive includes its native marketplace manifest and the shared `plugins/factory/plugin.json` identity file that the isolated launcher fingerprints. Claude Code also receives its native `plugins/factory/.claude-plugin/plugin.json` manifest. The version must agree across both plugin manifests and the Claude Code marketplace entry.

The package command requires `--source-commit` with the full SHA of the clean worktree `HEAD`. It refuses staged, unstaged, or untracked files in package paths. To build an older revision, check it out in a clean worktree first. A build does not read uncommitted files even if they have the same path as committed inputs.

```sh
SOURCE_COMMIT="$(git rev-parse HEAD)"
python3 scripts/package_factory.py --target codex \
  --source-commit "$SOURCE_COMMIT" \
  --output dist/factory-0.14.12-codex.zip
python3 scripts/package_factory.py --target claude-code \
  --source-commit "$SOURCE_COMMIT" \
  --output dist/factory-0.14.12-claude-code.zip
```

For each ZIP, the packager writes a detached file named `<zip-name>.provenance.json`. It lists the target, version, source commit, ZIP SHA-256, and each member's path, Git mode, size, and SHA-256. This metadata is an integrity record, not a digital signature.

`scripts/factory_package_smoke.py` validates provenance and all archive members before extraction. It rejects unsafe, duplicate, case-fold-colliding, or Unicode-normalization-colliding paths; Windows-reserved names, invalid characters, and trailing spaces or periods; missing manifests; target or version mismatches; and changed ZIP or member bytes. After these checks it installs the plugin using the intended native CLI under a temporary home and config directory, compares every installed plugin byte and mode with the ZIP, checks the installed plugin path, enabled state, and eight skills, then invokes both `factory --help` and `factory self-host identity`. The identity result must have a valid runner fingerprint and confirm isolated Python 3.11 or newer; the smoke run exercises launcher fallback when an older system Python is available. Use `--static-only` to run archive checks without installation.

Codex archives contain `.agents/plugins/marketplace.json` and `plugins/factory/plugin.json`. Claude Code archives contain `.claude-plugin/marketplace.json`, the shared `plugins/factory/plugin.json` runtime identity, and `plugins/factory/.claude-plugin/plugin.json`; the marketplace references `./plugins/factory` relative to its root. Both targets retain the same executable launcher, which finds its plugin root from its own location. Skills use `${CLAUDE_PLUGIN_ROOT}` under Claude Code and the loaded skill path under Codex.
