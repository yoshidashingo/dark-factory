# Packaging

`scripts/package_factory.py` creates deterministic target archives from committed Git blobs. Both ZIPs include the MIT `LICENSE` (at the archive root and inside `plugins/factory/`, so an installed plugin keeps it), every `docs/*.md` guide linked by `README.md`, every Lean root declared in `formal/lakefile.toml`, the Lean toolchain and project file, and the static support files used by `tests/test_lean.py`. They also include the same committed `factory` Python package, portable `bin/factory` launcher, and eight skills. Each archive includes its native marketplace manifest and the shared `plugins/factory/plugin.json` identity file that the isolated launcher fingerprints. Claude Code also receives its native `plugins/factory/.claude-plugin/plugin.json` manifest. The version must agree across both plugin manifests and the Claude Code marketplace entry.

The package command requires `--source-commit` with the full SHA of the clean worktree `HEAD`. It refuses staged, unstaged, or untracked files in package paths. To build an older revision, check it out in a clean worktree first. A build does not read uncommitted files even if they have the same path as committed inputs.

```sh
SOURCE_COMMIT="$(git rev-parse HEAD)"
python3 scripts/package_factory.py --target codex \
  --source-commit "$SOURCE_COMMIT" \
  --output dist/factory-0.17.2-codex.zip
python3 scripts/package_factory.py --target claude-code \
  --source-commit "$SOURCE_COMMIT" \
  --output dist/factory-0.17.2-claude-code.zip
```

For each ZIP, the packager writes a detached file named `<zip-name>.provenance.json`. It lists the target, version, source commit, ZIP SHA-256, and each member's path, Git mode, size, and SHA-256. This metadata is an integrity record, not a digital signature.

`scripts/factory_package_smoke.py` validates provenance and all archive members before extraction. It rejects unsafe, duplicate, case-fold-colliding, or Unicode-normalization-colliding paths; Windows-reserved names, invalid characters, and trailing spaces or periods; missing manifests; target or version mismatches; and changed ZIP or member bytes. After these checks it installs the plugin using the intended native CLI under a temporary home and config directory, compares every installed plugin byte and mode with the ZIP, checks the installed plugin path, enabled state, and eight skills, then invokes both `factory --help` and `factory self-host identity`. The identity result must have a valid runner fingerprint and confirm isolated Python 3.11 or newer; the smoke run exercises launcher fallback when an older system Python is available, and otherwise records `fallback: not_exercised` with the reason. Use `--static-only` to run archive checks without installation.

The report records the operating system, architecture, Python and Git versions under `environment`. A result covers only that platform. On Windows, file modes do not exist and are not compared (`installed_modes_verified: false`), and the launcher is started with the current Python. This Windows path has been tested only with substitutes, not on a Windows computer.

### Check an update from an older release

`--upgrade-from` installs an older build first, replaces the contents of the same registered marketplace, and updates the plugin with the native CLI. Build the older ZIP with the packager of its own tagged commit.

```sh
python3 scripts/factory_package_smoke.py --target codex \
  --zip dist/factory-0.17.2-codex.zip \
  --upgrade-from dist/factory-0.14.11-codex.zip
```

The report's `install.upgrade.from` holds the version, source commit, enabled state and loaded path before the update; `install` holds them after it. The check fails if the CLI lists the old version or more than one Factory record, if a file of the old version remains in the loaded plugin, if a file differs from the new ZIP, or if the plugin is not enabled. `previous_copy_remains` says whether the CLI kept an unused copy of the old version. The check finds skills; it does not run them with a model.

The older ZIP may also be another build of the same version, for example an earlier candidate. Its plugin files must differ from the new ones, because the check could not otherwise tell whether the update did anything. Codex replaces the files when `plugin add` runs again. With Claude Code and a local marketplace, `plugin update` succeeds with "already at the latest version", says that it reads the plugin from the marketplace folder, and leaves the old files in the installed copy. So the check records the output in `update_command_output` with `update_command_replaced_files: false` and goes on with `plugin uninstall` and `plugin install`, which bring the installed copy into line. Do the same by hand when you replace a build without a new version number. Marketplaces on GitHub were not tested, nor which copy a session loads. Claude Code may read a plugin of a local marketplace directly from its folder (`readFromFolder`), so both that folder and the installed copy are compared with the ZIP.

A response without an explicit `enabled: true` fails the check. Observed on 2026-12-22 on macOS arm64 with Codex CLI 0.162.1 and Claude Code 2.1.351 in temporary profiles; other versions and systems were not tested.

Codex archives contain `.agents/plugins/marketplace.json` and `plugins/factory/plugin.json`. Claude Code archives contain `.claude-plugin/marketplace.json`, the shared `plugins/factory/plugin.json` runtime identity, and `plugins/factory/.claude-plugin/plugin.json`; the marketplace references `./plugins/factory` relative to its root. Both targets retain the same executable launcher, which finds its plugin root from its own location. Skills use `${CLAUDE_PLUGIN_ROOT}` under Claude Code and the loaded skill path under Codex.
