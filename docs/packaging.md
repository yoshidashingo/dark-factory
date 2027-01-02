# Packaging

`scripts/package_factory.py` creates deterministic target archives from committed Git blobs. All three ZIPs include the MIT `LICENSE` (at the archive root and inside `plugins/factory/`, so an installed plugin keeps it), every `docs/*.md` guide linked by `README.md`, every Lean root declared in `formal/lakefile.toml`, the Lean toolchain and project file, and the static support files used by `tests/test_lean.py`. They share the committed `factory` Python package, portable `launcher/factory` launcher and `plugins/factory/plugin.json` identity file that the isolated launcher fingerprints. Codex and Claude Code retain their native marketplace manifests and eight skills. Claude Code also receives its native `plugins/factory/.claude-plugin/plugin.json` manifest. The version must agree across both plugin manifests and the Claude Code marketplace entry. OpenCode receives eight local skills with `factory-` IDs and launcher instructions specific to OpenCode.

All three ZIPs ship the committed `scripts/factory_doctor.py` and `scripts/factory_recipe_check.py` at the archive root. Each copy under `plugins/factory/scripts/` changes only the `PLUGIN_ROOT` line so it works after installation. Direct marketplace installs from Git have these scripts only in the source checkout at its root. Other repository scripts and `examples/` are excluded from the ZIPs. See [operator tools](operator-tools.md) for invocation and Docker precautions.

The package command requires `--source-commit` with the full SHA of the clean worktree `HEAD`. It refuses staged, unstaged, or untracked files in package paths. To build an older revision, check it out in a clean worktree first. A build does not read uncommitted files even if they have the same path as committed inputs.

```sh
SOURCE_COMMIT="$(git rev-parse HEAD)"
python3 scripts/package_factory.py --target codex \
  --source-commit "$SOURCE_COMMIT" \
  --output dist/factory-0.19.0-codex.zip
python3 scripts/package_factory.py --target claude-code \
  --source-commit "$SOURCE_COMMIT" \
  --output dist/factory-0.19.0-claude-code.zip
python3 scripts/package_factory.py --target opencode \
  --source-commit "$SOURCE_COMMIT" \
  --output dist/factory-0.19.0-opencode.zip
```

For each ZIP, the packager writes a detached file named `<zip-name>.provenance.json`. It lists the target, version, source commit, ZIP SHA-256, and each member's path, Git mode, size, and SHA-256. This metadata is an integrity record, not a digital signature.

`scripts/factory_package_smoke.py` validates provenance and all archive members before extraction. It rejects unsafe, duplicate, case-fold-colliding, or Unicode-normalization-colliding paths, Windows-reserved names, invalid characters, trailing spaces or periods, missing manifests, target or version mismatches, and changed ZIP or member bytes. Use `--static-only` to stop after archive checks.

The full smoke check uses temporary home and config directories. It checks the marketplace installation and enabled state through the Codex or Claude Code CLI, or registers the extracted skill directory with OpenCode and checks the loaded IDs, paths, descriptions and bodies. It compares installed plugin bytes and modes with the ZIP, checks the loaded path and eight skills, then invokes both `factory --help` and `factory self-host identity`. The identity result must have a valid runner fingerprint and confirm isolated Python 3.12 or newer (Factory supports 3.12 and 3.14 only). The smoke run exercises launcher fallback when an older system Python is available, and otherwise records `fallback: not_exercised` with the reason.

The report records the operating system, architecture, Python and Git versions under `environment`. A result covers only that platform. On Windows, file modes do not exist and are not compared (`installed_modes_verified: false`), and the launcher is started with the current Python. This Windows path has been tested only with substitutes, not on a Windows computer.

## Install the OpenCode package

The `opencode` target uses the [local skills configuration](https://opencode.ai/docs/skills/) of OpenCode v2.7.0. It ships Skills and the Factory CLI. There is no JavaScript plugin or marketplace registration. Neither `opencode plugin add` nor `opencode plugin update` applies to this ZIP. Factory model stages still use Codex CLI or Claude Code. These instructions describe the target version. Record actual CLI results separately. A released ZIP of 0.18.8 or earlier keeps the launcher at `plugins/factory/bin/factory`, so use that path in the commands below for such a ZIP.

1. Obtain the ZIP and its adjacent `.provenance.json` from a trusted release. Compare the target (`opencode`), version (`0.19.0`), full source commit and ZIP SHA-256 with independently trusted values. Stop on any mismatch or missing value. From a trusted source checkout, set `SOURCE_COMMIT` to the approved full commit and run the archive check before extracting.

   ```sh
   ZIP=/path/to/factory-opencode.zip
   shasum -a 256 "$ZIP"
   python3 scripts/factory_package_smoke.py --target opencode \
     --zip "$ZIP" --source-commit "$SOURCE_COMMIT" --static-only
   ```

2. After verification, extract into a new, empty directory in a private location outside any project or automatic skill search path. Keep the whole tree together. Use Python 3.12 or 3.14.

   ```sh
   DIR="$(mktemp -d "$HOME/factory-0.19.0-opencode.XXXXXXXX")" &&
     unzip -q "$ZIP" -d "$DIR" &&
     python3 -I -S -B "$DIR/plugins/factory/launcher/factory" --help &&
     python3 -I -S -B "$DIR/plugins/factory/launcher/factory" self-host identity &&
     printf '%s\n' "$DIR/plugins/factory/skills"
   ```

   Use all three flags for both commands. The identity check requires isolated startup and rejects bytecode caches in the runtime directory. If you previously ran the launcher without these flags, repeat step 2 in a fresh directory. Continue only when the final line prints the absolute skills path.

3. Back up the active OpenCode configuration. In `opencode.json` or `opencode.jsonc`, add the absolute path printed above once to the `skills` array. Merge this example into the existing configuration, preserving other settings and skill sources. Replace the example path with the real one.

   ```json
   {"skills": ["/absolute/path/to/factory-0.19.0-opencode.XXXXXXXX/plugins/factory/skills"]}
   ```

4. Restart OpenCode v2.7.0 in a trusted project. Discovery can still be running at the first request. Query the same authenticated loopback server each time. A standalone command starts a fresh instance on each attempt. In two private terminals in the same project, set both `OPENCODE_PASSWORD` and `OPENCODE_SERVER_PASSWORD` to the same fresh, random value through the environment. Keep credentials out of command arguments and logs. In the first terminal, run `opencode serve --hostname 127.0.0.1 --port 41980` with an unused port. Confirm that the server itself reports the expected loopback URL. Stop if startup fails or the address differs. In the second terminal, run the commands below with that port. The raw response contains skill bodies.

   ```sh
   opencode --version
   opencode api --server http://127.0.0.1:41980 GET /api/skill | python3 -I -S -B -c '
   import json, sys
   for item in json.load(sys.stdin)["data"]:
       if item["id"].startswith("factory-"):
           print(item["id"], item["path"])'
   ```

   Expect exactly one entry for each of `@factory-start`, `@factory-issue`, `@factory-status`, `@factory-stage`, `@factory-graph`, `@factory-serve`, `@factory-issue-refine` and `@factory-knowledge-update`. The API omits the leading `@`. Each path must match the absolute `<registered-directory>/<id>/SKILL.md` under this installation. The skill resolves `../../launcher/factory` from that file's directory. If only entries are missing, repeat the query on that server for up to 30 seconds. Stop on any error, unexpected or duplicate Factory ID, path mismatch or timeout. Stop the temporary server and clear its credentials in both terminals when finished, including on failure. Inspect user and project settings, parent directories, `.opencode` and compatibility sources such as `.agents/skills` and `.claude/skills` for conflicts. Resolve conflicting registrations and restart before using a skill.

To update, verify the new release and extract to a separate versioned directory. Replace just the previous Factory entry in `skills`, then restart and repeat the path checks. Keep the previous directory and configuration backup. To roll back, restore the previous path, restart and repeat the checks. For a first install, remove only the new entry to undo registration.

For a full smoke check use `--target opencode --opencode-cli /path/to/opencode` with the same ZIP and commit arguments, omitting `--static-only`. Run in an isolated POSIX environment outside project configuration, without credentials or user data. Block external network access and automatic updates before starting the CLI. Allow private loopback for the skill API. Temporary profiles alone cannot enforce these restrictions. If isolation is unavailable, record the real CLI check as untested.

The full OpenCode smoke check requires Python's `os` module to provide `killpg`, `waitid`, `WNOWAIT`, `P_PID`, `WEXITED`, `WNOHANG` and `CLD_EXITED`. On macOS use Python 3.14 with all these features. On macOS with Python 3.12 the check refuses to launch OpenCode and the test suite skips the five tests that start a mock OpenCode CLI. Report these skips separately from passes. The static ZIP check and the Factory launcher also run on Python 3.12.

Cleanup reaps the process group leader and then probes the group using signal zero. Only `ESRCH` within two seconds confirms removal. If `SIGKILL` succeeded and any earlier `SIGTERM` also succeeded, the check can wait for helpers to disappear. On macOS only, it can also retry a probe that returns `EPERM` during this same interval.

Sending `SIGTERM` or `SIGKILL` on macOS can itself return `EPERM` after the leader exits. Cleanup must then confirm the exit, reap the leader and observe `ESRCH` on the very first probe. A signal that found the group already absent also requires immediate confirmation. A remaining group at the deadline, a genuine permission failure or an inconclusive check fails the smoke check.

The CLI must report v2.7.0. For each registration the check starts one authenticated server and allows 30 seconds for startup and discovery. Only an incomplete list of otherwise valid entries can be retried. All eight Factory IDs, paths, names, descriptions and exact bodies must match the inspected ZIP. A missing `autoinvoke` field provides no evidence of the effective setting. With `--upgrade-from`, the check switches one registration between separately extracted directories in the same temporary profile. It verifies the previous build, the candidate, rollback to the previous build and restoration of the candidate. The report records the first three stages under `install.upgrade` as `from`, `to` and `rollback`, and the restored candidate under `install`. There is no earlier published OpenCode ZIP for this first release. A distinct trusted candidate of the same version with different plugin files can exercise replacement. Without one, report the update and rollback checks as untested.

## Check an update from an older release

For Codex and Claude Code, `--upgrade-from` installs an older build first, replaces the contents of the same registered marketplace, and updates the plugin with the native CLI. Build the older ZIP with the packager of its own tagged commit.

```sh
python3 scripts/factory_package_smoke.py --target codex \
  --zip dist/factory-0.19.0-codex.zip \
  --upgrade-from dist/factory-0.14.11-codex.zip
```

The report's `install.upgrade.from` holds the version, source commit, enabled state and loaded path before the update; `install` holds them after it. The check fails if the CLI lists the old version or more than one Factory record, if a file of the old version remains in the loaded plugin, if a file differs from the new ZIP, or if the plugin is not enabled. `previous_copy_remains` says whether the CLI kept an unused copy of the old version. The check finds skills; it does not run them with a model.

A release of 0.17.x or earlier registers the marketplace as `dark-factory`. For such a ZIP the check follows the reinstall steps in the [README](../README.md) (remove the old plugin and marketplace, add the new one, install `factory@factory`) and fails if the old record or marketplace remains. The package under test must use the name `factory`.

The older ZIP may also be another build of the same version, for example an earlier candidate. Its plugin files must differ from the new ones, because the check could not otherwise tell whether the update did anything. Codex replaces the files when `plugin add` runs again. With Claude Code and a local marketplace, `plugin update` succeeds with "already at the latest version", says that it reads the plugin from the marketplace folder, and leaves the old files in the installed copy. So the check records the output in `update_command_output` with `update_command_replaced_files: false` and goes on with `plugin uninstall` and `plugin install`, which bring the installed copy into line. Do the same by hand when you replace a build without a new version number. Marketplaces on GitHub were not tested, nor which copy a session loads. Claude Code may read a plugin of a local marketplace directly from its folder (`readFromFolder`), so both that folder and the installed copy are compared with the ZIP.

A response without an explicit `enabled: true` fails the check. Observed on 2026-12-22 on macOS arm64 with Codex CLI 0.162.1 and Claude Code 2.1.351 in temporary profiles; other versions and systems were not tested.

Codex archives contain `.agents/plugins/marketplace.json` and `plugins/factory/plugin.json`. Claude Code archives contain `.claude-plugin/marketplace.json`, the shared `plugins/factory/plugin.json` runtime identity, and `plugins/factory/.claude-plugin/plugin.json`; the marketplace references `./plugins/factory` relative to its root. Both targets retain the same executable launcher, which finds its plugin root from its own location. Skills use `${CLAUDE_PLUGIN_ROOT}` under Claude Code and the loaded skill path under Codex.
