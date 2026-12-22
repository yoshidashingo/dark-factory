# Release versions and source identity

Factory packages are built from a committed Git tree. A release candidate is the pair of a target ZIP and its detached `.provenance.json` file. The sidecar records the full source commit, target, version, ZIP SHA-256, and each archive member's path, Git mode, byte count, and SHA-256.

The current package version is `0.14.12`. Keep it synchronized in `scripts/package_factory.py`, `plugins/factory/plugin.json`, `plugins/factory/.claude-plugin/plugin.json`, and the `version` field for Factory in `.claude-plugin/marketplace.json`. The packager checks the four source manifests before creating either target. The Codex marketplace continues to use its Codex-specific source and policy fields.

## Build a candidate

Start from the exact commit to release in a clean worktree. The packager requires a full commit ID equal to `HEAD` and rejects staged, unstaged, or untracked package inputs. It reads file bytes and executable modes from Git objects; it does not package working tree contents.

```sh
SOURCE_COMMIT="$(git rev-parse HEAD)"
python3 scripts/package_factory.py \
  --target codex \
  --source-commit "$SOURCE_COMMIT" \
  --output dist/factory-0.14.12-codex.zip
python3 scripts/package_factory.py \
  --target claude-code \
  --source-commit "$SOURCE_COMMIT" \
  --output dist/factory-0.14.12-claude-code.zip
```

The ZIP has a fixed member order, timestamp, storage method, and Git-derived mode. Rebuilding from the same commit for the same target produces the same ZIP bytes. The detached sidecar is canonical JSON and is written next to the ZIP as `<zip-name>.provenance.json`.

## Verify a candidate

Run the smoke command for the exact target and commit:

```sh
python3 scripts/factory_package_smoke.py \
  --zip dist/factory-0.14.12-codex.zip \
  --target codex \
  --source-commit "$SOURCE_COMMIT"
python3 scripts/factory_package_smoke.py \
  --zip dist/factory-0.14.12-claude-code.zip \
  --target claude-code \
  --source-commit "$SOURCE_COMMIT"
```

By default the smoke command extracts only after validating every archive path, manifest, byte digest, mode, version, target, and ZIP hash. It then installs through the native CLI in temporary `HOME` and `CODEX_HOME` or `CLAUDE_CONFIG_DIR` directories, compares installed plugin bytes with the ZIP, checks the installed plugin inventory and configured skills, and runs both `factory --help` and `factory self-host identity`. The identity check requires a valid runner fingerprint, isolated Python 3.11 or newer, and tests fallback when an older system Python is first on `PATH`. The temporary directories are removed at exit. Use `--static-only` to verify an archive without invoking a CLI.

The ZIP SHA-256 detects a changed archive when compared with the detached sidecar. Member digests allow each packaged file and mode to be checked. The sidecar is not signed: it proves consistency between the supplied ZIP and metadata, not who produced or approved them. Preserve both files together in the trusted release record and compare them with the independently pinned source commit.

To rebuild a previous candidate, create a clean detached worktree at its recorded full commit, then run the same target command with that SHA. Do not move a tag or publish a release as part of this local rebuild. Tag creation and publication remain separate, explicit release actions.

## Version recovery

If a candidate fails verification, retain its files and failure output as a rejected candidate. Rebuild from the last reviewed full commit in a clean worktree, then rerun both target checks. Never edit a ZIP or its sidecar in place to make their hashes agree; any changed member requires a new build and fresh verification.
