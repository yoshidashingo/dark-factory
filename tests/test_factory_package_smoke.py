from __future__ import annotations

import errno
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest import mock

from scripts import factory_package_smoke as smoke_module
from scripts import package_factory


TEST_COMMIT = "1" * 40
_TEST_LAKEFILE = (
    b'name = "FactoryFormal"\n[[lean_lib]]\nname = "FactoryFormal"\nroots = [\n'
    b'  "OrderModel", "OrderInvariant", "RecipeApproval", "ReviewVerdicts",\n'
    b'  "SelfHostPolicy", "StageGate", "BusinessRules", "ChangeRisk", "FutureRoot"\n]\n'
)


def write_test_zip(
    path: Path,
    *,
    target: str = "codex",
    japanese_navigation: bool = False,
    reverse_language_link: bool = True,
    include_japanese_readme: bool = True,
    include_japanese_guide: bool = True,
    extra_members: list[tuple[str, bytes]] | None = None,
    duplicate: str | None = None,
    omit: set[str] | None = None,
    member_overrides: dict[str, bytes] | None = None,
    metadata_overrides: dict[str, object] | None = None,
    marketplace_name: str = "factory",
    launcher_dir: str = "launcher",
) -> Path:
    marketplace_path = package_factory.CODEX_MARKETPLACE if target == "codex" else package_factory.CLAUDE_MARKETPLACE
    plugin_path = package_factory.CODEX_PLUGIN if target == "codex" else package_factory.CLAUDE_PLUGIN
    marketplace = (
        {"name": marketplace_name, "plugins": [{"name": "factory", "source": {"source": "local", "path": "./plugins/factory"}}]}
        if target == "codex"
        else {
            "name": marketplace_name,
            "owner": {"name": "Test Maintainers"},
            "plugins": [{"name": "factory", "source": "./plugins/factory", "version": package_factory.VERSION}],
        }
    )
    plugin = (
        {"$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json", "name": "factory", "version": package_factory.VERSION, "description": "Test Factory."}
        if target == "codex"
        else {"name": "factory", "version": package_factory.VERSION, "description": "Test Factory."}
    )
    runtime_plugin = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": "factory",
        "version": package_factory.VERSION,
        "description": "Test Factory.",
    }
    english_readme = (
        b"[Business rules](docs/business-rules.md)\n"
        b"[Change risk](docs/change-risk.md)\n"
        b"[Clarification](docs/clarification.md)\n"
        b"[Evidence learning](docs/evidence-learning.md)\n"
        b"[Self-hosting](docs/self-hosting.md)\n"
        b"[Self-host migration](docs/self-host-migration.md)\n"
    )
    if japanese_navigation:
        english_readme += b'<a href="README-ja.md">Japanese</a>\n'
    members: dict[str, tuple[bytes, str]] = {
        marketplace_path: (json.dumps(marketplace).encode(), "100644"),
        plugin_path: (json.dumps(plugin).encode(), "100644"),
        "LICENSE": (b"Test license.\n", "100644"),
        "plugins/factory/LICENSE": (b"Test license.\n", "100644"),
        "README.md": (english_readme, "100644"),
        "docs/business-rules.md": (b"# Business rules\n", "100644"),
        "docs/change-risk.md": (b"# Change risk\n", "100644"),
        "docs/clarification.md": (b"# Clarification\n", "100644"),
        "docs/evidence-learning.md": (b"# Evidence learning\n", "100644"),
        "docs/self-hosting.md": (b"# Self-hosting\n", "100644"),
        "docs/self-host-migration.md": (b"# Self-host migration\n", "100644"),
        "docs/lean.md": (b"# Lean\n", "100644"),
        "formal/ChangeRisk.lean": (b"theorem t : True := by trivial\n", "100644"),
        "formal/OrderModel.lean": (b"theorem t : True := by trivial\n", "100644"),
        "formal/OrderInvariant.lean": (b"theorem t : True := by trivial\n", "100644"),
        "formal/RecipeApproval.lean": (b"theorem t : True := by trivial\n", "100644"),
        "formal/ReviewVerdicts.lean": (b"theorem t : True := by trivial\n", "100644"),
        "formal/SelfHostPolicy.lean": (b"theorem t : True := by trivial\n", "100644"),
        "formal/BusinessRules.lean": (b"theorem t : True := by trivial\n", "100644"),
        "formal/StageGate.lean": (b"theorem t : True := by trivial\n", "100644"),
        "formal/FutureRoot.lean": (b"theorem t : True := by trivial\n", "100644"),
        "formal/lakefile.toml": (_TEST_LAKEFILE, "100644"),
        "formal/lean-toolchain": (b"leanprover/lean4:v4.31.0\n", "100644"),
        "formal/runtime_order_model.py": (b"VALUE = True\n", "100644"),
        "formal/self_host_policy_vectors.json": (b'{"schema_version":1}\n', "100644"),
        "tests/test_lean.py": (b"import unittest\n", "100644"),
        f"plugins/factory/{launcher_dir}/factory": (b"#!/usr/bin/env python3\nprint('factory')\n", "100755"),
        "plugins/factory/factory/__init__.py": (b"\n", "100644"),
        "plugins/factory/factory/__main__.py": (b"\n", "100644"),
        "plugins/factory/factory/clarification.py": (b"VALUE = 'clarification'\n", "100644"),
        "plugins/factory/factory/risk.py": (b"VALUE = 'risk'\n", "100644"),
        "plugins/factory/factory/codekb.py": (b"VALUE = 'codekb'\n", "100644"),
        "plugins/factory/factory/codekb_draft.py": (b"VALUE = 'codekb_draft'\n", "100644"),
        "plugins/factory/factory/storage.py": (b"VALUE = 'storage'\n", "100644"),
        "plugins/factory/factory/scaffold.py": (b"VALUE = 'scaffold'\n", "100644"),
        "plugins/factory/factory/conditions.py": (b"VALUE = 'conditions'\n", "100644"),
        "plugins/factory/factory/expectations.py": (b"VALUE = 'expectations'\n", "100644"),
        "plugins/factory/factory/improvements.py": (b"VALUE = 'improvements'\n", "100644"),
        "plugins/factory/factory/interventions.py": (b"VALUE = 'interventions'\n", "100644"),
        "plugins/factory/factory/publish.py": (b"VALUE = 'publish'\n", "100644"),
        "plugins/factory/factory/pr_status.py": (b"VALUE = 'pr_status'\n", "100644"),
        "plugins/factory/factory/knowledge_trace.py": (b"VALUE = 'knowledge_trace'\n", "100644"),
        "plugins/factory/factory/retrospective.py": (b"VALUE = 'retrospective'\n", "100644"),
        "plugins/factory/factory/split_trace.py": (b"VALUE = 'split_trace'\n", "100644"),
        "plugins/factory/factory/domain_knowledge.py": (b"VALUE = 'domain'\n", "100644"),
        "plugins/factory/factory/issue_refine.py": (b"VALUE = 'refine'\n", "100644"),
        "plugins/factory/factory/queue_dispatch.py": (b"VALUE = 'queue'\n", "100644"),
    }
    if japanese_navigation and include_japanese_readme:
        japanese_readme = b"# Japanese\n"
        if reverse_language_link:
            japanese_readme += b'<a href="README.md">English version</a>\n'
        japanese_readme += b"[Japanese guide](docs/japanese-only.md)\n"
        members["README-ja.md"] = (japanese_readme, "100644")
        if include_japanese_guide:
            members["docs/japanese-only.md"] = (b"# Japanese guide\n", "100644")
    members[package_factory.CODEX_PLUGIN] = (json.dumps(runtime_plugin).encode(), "100644")
    if target == "opencode":
        del members[marketplace_path], members[plugin_path]
    for script in package_factory.OPERATOR_PATHS:
        source = b'PLUGIN_ROOT = ROOT / "plugins" / "factory"\n'
        members[script] = (source, "100644")
        members[f"plugins/factory/{script}"] = (b"PLUGIN_ROOT = ROOT\n", "100644")
    skills = package_factory.OPENCODE_SKILLS if target == "opencode" else package_factory.SKILLS
    skill_body = f"\nOpenCode: ../../{launcher_dir}/factory\n".encode() if target == "opencode" else b""
    for skill in skills:
        members[f"plugins/factory/skills/{skill}/SKILL.md"] = (
            f"---\nname: {skill}\ndescription: test.\n---\n".encode() + skill_body,
            "100644",
        )
    for name, body in (member_overrides or {}).items():
        if name not in members:
            raise AssertionError(f"test override target is not a package member: {name}")
        members[name] = (body, members[name][1])
    for name, body in extra_members or []:
        members[name] = (body, "100644")
    for name in omit or set():
        members.pop(name, None)
    if duplicate is not None:
        members[duplicate] = (b"duplicate payload", "100644")

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as archive:
            for name in sorted(members):
                body, mode = members[name]
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.create_system = 3
                info.external_attr = (int(mode, 8) & 0xFFFF) << 16
                archive.writestr(info, body)
            if duplicate is not None:
                info = zipfile.ZipInfo(duplicate, date_time=(1980, 1, 1, 0, 0, 0))
                info.create_system = 3
                info.external_attr = (0o100644 & 0xFFFF) << 16
                archive.writestr(info, b"duplicate payload two")
    with zipfile.ZipFile(path) as archive:
        records = []
        for info in archive.infolist():
            data = archive.read(info)
            mode = (info.external_attr >> 16) & 0xFFFF
            records.append({
                "path": info.filename,
                "mode": f"{mode:o}",
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            })
    metadata: dict[str, object] = {
        "schema_version": 1,
        "target": target,
        "version": package_factory.VERSION,
        "source_commit": TEST_COMMIT,
        "zip_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "members": records,
    }
    metadata.update(metadata_overrides or {})
    path.with_suffix(path.suffix + ".provenance.json").write_bytes(package_factory._canonical_json(metadata))
    return path


# Stands in for both CLIs. FAKE_CLI_BUG makes an update go wrong in one way.
_FAKE_CLI = """#!%s -B
import json, os, shutil, sys
from pathlib import Path
codex = "CODEX_HOME" in os.environ
home = Path(os.environ["CODEX_HOME" if codex else "CLAUDE_CONFIG_DIR"])
state, args, bug = home / "state.json", sys.argv[1:], %r
data = json.loads(state.read_text()) if state.exists() else {}
def install():
    source = Path(data["root"]) / "plugins/factory"
    manifest = "plugin.json" if codex else ".claude-plugin/plugin.json"
    version = json.loads((source / manifest).read_text())["version"]
    if data.get("path") and (bug == "not updated" or (not codex and version == data["version"])):
        return
    target = home / "cache" / ("same" if bug == "old files stay" else version)
    if bug != "old files stay":
        shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(source, target, dirs_exist_ok=True)
    data.update(version=version, path=str(target))
def registered():
    path = ".agents/plugins/marketplace.json" if codex else ".claude-plugin/marketplace.json"
    return json.loads((Path(data["root"]) / path).read_text())["name"]
def require_id(value):
    if value != "factory@" + data["market"]:
        sys.exit("unknown plugin " + value)
if args == ["--version"]:
    print("fake 1.0")
elif args[1:3] == ["marketplace", "add"]:
    data["root"] = args[3]
    data["market"] = registered()
elif args[1:3] == ["marketplace", "update"]:
    if args[3] != data["market"]:
        sys.exit("unknown marketplace")
elif args[1:3] == ["marketplace", "remove"]:
    if args[3] != data["market"]:
        sys.exit("unknown marketplace")
    if bug != "old marketplace stays":
        data.pop("market")
elif args[1:3] == ["marketplace", "list"]:
    print(data.get("market", "") + (" dark-factory" if bug == "old marketplace stays" else ""))
elif args[1] in ("add", "install", "update"):
    require_id(args[2])
    data["market"] = registered()
    install()
    print(json.dumps({"installedPath": data["path"]}))
elif args[1] in ("uninstall", "remove"):
    require_id(args[2])
    if bug == "old record stays":
        data["leftover"] = data["market"]
    shutil.rmtree(data["path"])
    data.pop("path")
elif args[1] == "list":
    row = {"id": "factory@" + data["market"], "version": data["version"],
           "enabled": bug != "disabled", "installPath": data["path"]}
    if bug == "no enabled state":
        row.pop("enabled")
    if bug == "enabled is text":
        row.update(enabled="true", isEnabled=True)
    if bug == "enabled is null":
        row.update(enabled=None, active=True)
    if bug == "no enabled state":
        row["active"] = True
    if not codex:
        row["readFromFolder"] = {"other folder": data["root"] + "/other", "outside folder": "/usr/lib"}.get(
            bug, data["root"] + "/plugins/factory")
    rows = [{"id": "other@factory", "version": "1.0", "enabled": True}, row]
    if "leftover" in data:
        rows.append({**row, "id": "factory@" + data["leftover"]})
    if bug == "two records":
        rows.append({**row, "scope": "project", "enabled": False})
    print(json.dumps(rows))
elif args[1] == "details":
    print(" ".join(p.parent.name for p in Path(data["path"]).glob("skills/*/SKILL.md")))
state.write_text(json.dumps(data))
"""
_FAKE_LAUNCHER = b"""#!/usr/bin/env python3
import json, sys
print(json.dumps({"runner_sha256": "a" * 64, "python": {"python_version": "3.14.0", "isolated": True,
      "no_site": True, "dont_write_bytecode": True}}) if "identity" in sys.argv else "usage: factory")
"""

_FAKE_OPENCODE = """#!%s -B
import hashlib, json, os, sys, time
from pathlib import Path
bug = %r
assert os.environ["OPENCODE_DISABLE_AUTOUPDATE"] == os.environ["OPENCODE_DISABLE_MODELS_FETCH"] == "1"
if sys.argv[1:] == ["--version"]:
    print("opencode v2.7.0-beta" if bug == "version" else "opencode v2.7.0")
    sys.exit(0)
secret = os.environ["OPENCODE_PASSWORD"]
assert secret and os.environ["OPENCODE_SERVER_PASSWORD"] == secret
assert not any(secret in arg for arg in sys.argv)
fingerprint = hashlib.sha256(secret.encode()).hexdigest()
config = Path(os.environ["XDG_CONFIG_HOME"]) / "opencode/opencode.json"
assert config.is_relative_to(Path.home())
source, = json.loads(config.read_text())["skills"]
assert Path(source).is_absolute()
state = config.with_name("server")
if sys.argv[1] == "serve":
    assert sys.argv[2:5] == ["--hostname", "127.0.0.1", "--port"]
    port = int(sys.argv[5])
    assert 0 < port <= 65535
    count = json.loads(state.read_text())["count"] + 1 if state.exists() else 1
    url = "http://127.0.0.1:" + str(port)
    with Path(__file__).with_name("servers").open("a") as log:
        print(os.getpid(), file=log)
    state.write_text(json.dumps(dict(pid=os.getpid(), url=url, key=fingerprint,
                                     source=source, count=count, attempt=0)))
    if bug == "early exit":
        sys.exit("SECRET-CLI-OUTPUT")
    if bug == "no readiness":
        time.sleep(60)
    print("server listening on " + ("http://127.0.0.1:0" if bug == "address" else url) + "/", flush=True)
    time.sleep(60)
    sys.exit(1)
server = json.loads(state.read_text())
assert sys.argv[1:] == ["api", "--server", server["url"], "GET", "/api/skill"]
assert server["key"] == fingerprint and server["source"] == source
os.kill(server["pid"], 0)
server["attempt"] += 1
state.write_text(json.dumps(server))
if bug == "error":
    sys.exit("SECRET-CLI-OUTPUT")
if bug == "blocked":
    time.sleep(60)
if bug == "malformed":
    print("SECRET-CLI-OUTPUT")
    sys.exit(0)
cache = config.with_name("cache")
if bug == "stale" and cache.exists():
    source = cache.read_text()
cache.write_text(source)
rows = []
for path in Path(source).glob("*/SKILL.md"):
    rows.append(dict(id=path.parent.name, name=path.parent.name, description="test.",
                     path=str(path), content=path.read_text().split("---", 2)[2][1:]))
if bug == "delayed" and server["attempt"] <= 2:
    rows = rows[:0 if server["attempt"] == 1 else 7]
if bug == "missing":
    rows.pop()
if bug == "whitespace":
    rows[0]["content"] += " "
if bug == "unknown":
    rows.append(dict(id="factory-unknown"))
if (bug == "rollback" and server["count"] == 3) or (bug == "restore" and server["count"] == 4):
    rows[0]["path"] = "SECRET-CLI-OUTPUT"
if bug == "server died":
    import signal
    os.kill(server["pid"], signal.SIGTERM)
    time.sleep(0.1)
if bug == "bad partial" and server["attempt"] == 1:
    rows.pop()
    rows[0]["content"] = "SECRET-CLI-OUTPUT"
if bug == "duplicate":
    rows.append(rows[0])
if bug == "disabled":
    rows[0]["autoinvoke"] = False
if bug in ("content", "description", "path", "name"):
    rows[0][bug] = "SECRET-CLI-OUTPUT"
rows.append(dict(id="builtin", content="SECRET-CLI-OUTPUT"))
if bug == "duplicate field":
    print('{"data": [], "data": ' + json.dumps(rows) + '}')
    sys.exit(0)
print(json.dumps({"location": {"directory": os.getcwd()}, "data": rows}))
"""


class OpenCodeCleanupTests(unittest.TestCase):
    def test_platform_and_waitid_requirements(self):
        with mock.patch.object(smoke_module, "os") as system, mock.patch.object(smoke_module, "sys") as runtime:
            system.name = "posix"
            runtime.platform = "darwin"
            for minor in (11, 12, 13, 14):
                runtime.version_info = (3, minor)
                self.assertEqual(smoke_module._opencode_processes_supported(), minor >= 13)
            runtime.platform = "linux"
            runtime.version_info = (3, 11)
            self.assertTrue(smoke_module._opencode_processes_supported())
            del system.WNOWAIT
            self.assertFalse(smoke_module._opencode_processes_supported())

    def test_missing_support_stops_before_version_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            with (
                mock.patch.object(smoke_module, "_opencode_processes_supported", return_value=False),
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError) as popen,
                self.assertRaisesRegex(smoke_module.SmokeError, "waitid"),
            ):
                smoke_module._install_opencode("opencode", root, home, root, {}, None)
            popen.assert_not_called()

    def cleanup_scenario(
        self, exits, signals, *, platform="darwin", timeout=False, late=False, immediate=False,
        tick=3, expected_sleeps=None, body_failure=None,
    ):
        # Simulate the kernel responses without ever signalling a real group.
        events = []
        child = mock.Mock(pid=42)
        child.wait.side_effect = lambda timeout: events.append("wait")
        if timeout:
            child.wait.side_effect = subprocess.TimeoutExpired("opencode", 2)
        replies = iter(signals)

        def send(pgid, sig):
            self.assertEqual(pgid, child.pid)
            self.assertEqual(sig == 0, "wait" in events)
            events.append(sig)
            reply = next(replies)
            if sig == 0 and late and isinstance(reply, ProcessLookupError):
                clock.monotonic.return_value = 3
            if isinstance(reply, Exception):
                raise reply

        def advance(seconds):
            self.assertGreater(seconds, 0)
            self.assertLessEqual(seconds, 0.02)
            clock.monotonic.return_value += tick

        with (
            mock.patch.object(smoke_module, "os") as system,
            mock.patch.object(smoke_module, "sys", platform=platform),
            mock.patch.object(smoke_module, "signal", SIGTERM=15, SIGKILL=9),
            mock.patch.object(smoke_module, "time") as clock,
            mock.patch.object(subprocess, "Popen", return_value=child),
        ):
            system.killpg.side_effect = send
            system.waitid.side_effect = exits
            clock.monotonic.return_value = 0
            clock.sleep.side_effect = advance
            try:
                with smoke_module._opencode_process(["opencode"], {}, Path(".")):
                    if body_failure is not None:
                        raise body_failure
            finally:
                child.wait.assert_called_once_with(timeout=2)
                child.stdout.close.assert_called_once_with()
                if immediate:
                    clock.sleep.assert_not_called()
                if expected_sleeps is not None:
                    self.assertEqual(clock.sleep.call_count, expected_sleeps)
        return events

    def test_darwin_denial_requires_exit_and_immediate_absence_after_reaping(self):
        exited = mock.Mock(si_pid=42)
        denied = PermissionError(errno.EPERM, "denied")
        absent = ProcessLookupError(errno.ESRCH, "gone")
        self.assertEqual(self.cleanup_scenario([exited] * 3, [denied, absent]), [9, "wait", 0])
        self.assertEqual(self.cleanup_scenario([exited] * 2, [absent, absent]), [9, "wait", 0])
        # The server exits between waitid and TERM. KILL must still cover helpers.
        self.assertEqual(
            self.cleanup_scenario([None] + [exited] * 4, [denied, denied, absent]), [15, 9, "wait", 0]
        )
        for probe in (None, denied, OSError(errno.EIO, "unknown")):
            with self.subTest(probe=probe), self.assertRaises(smoke_module.SmokeError):
                self.cleanup_scenario([exited] * 3, [denied, probe, absent], immediate=True)

    def test_cleanup_rejects_real_denials_missing_ownership_and_unconfirmed_removal(self):
        exited = mock.Mock(si_pid=42)
        denied = PermissionError(errno.EPERM, "denied")
        absent = ProcessLookupError(errno.ESRCH, "gone")
        for name, exits, signals, options in (
            ("live TERM", [None, None, exited], [denied, None, absent], {}),
            ("live KILL", [None] * 5, [None, denied, absent], {}),
            ("other OS", [exited] * 3, [denied, absent], {"platform": "linux"}),
            ("other errno", [exited] * 3, [PermissionError(errno.EACCES, "denied"), absent], {}),
            ("lost child", [ChildProcessError()], [], {}),
            ("lost before KILL", [exited, ChildProcessError()], [], {}),
            ("wrong child", [mock.Mock(si_pid=43)], [], {}),
            ("wait timeout", [exited] * 2, [None], {"timeout": True}),
            ("persistent group", [exited] * 2, [None, None], {}),
            ("unknown group", [exited] * 2, [None, denied], {}),
            ("late absence", [exited] * 2, [None, absent], {"late": True}),
        ):
            with self.subTest(name=name), self.assertRaises(smoke_module.SmokeError):
                self.cleanup_scenario(exits, signals, **options)

    def test_darwin_rechecks_only_after_delivering_kill_and_preserves_the_command_error(self):
        exited = mock.Mock(si_pid=42)
        denied = PermissionError(errno.EPERM, "denied")
        absent = ProcessLookupError(errno.ESRCH, "gone")
        self.assertEqual(
            self.cleanup_scenario([exited] * 2, [None, denied, absent], tick=0.02, expected_sleeps=1),
            [9, "wait", 0, 0],
        )
        self.assertEqual(
            self.cleanup_scenario([None, exited, exited], [None, None, denied, denied, absent],
                                  tick=0.02, expected_sleeps=2),
            [15, 9, "wait", 0, 0, 0],
        )
        with self.assertRaisesRegex(smoke_module.SmokeError, "command failed"):
            self.cleanup_scenario([exited] * 2, [None, denied, absent], tick=0.02, expected_sleeps=1,
                                  body_failure=smoke_module.SmokeError("command failed"))

    def test_darwin_rechecks_share_one_deadline_and_require_timely_absence(self):
        exited = mock.Mock(si_pid=42)
        denied = PermissionError(errno.EPERM, "denied")
        absent = ProcessLookupError(errno.ESRCH, "gone")
        for name, probes in (("denied", [denied, denied]), ("still present", [denied, None])):
            with self.subTest(name=name), self.assertRaises(smoke_module.SmokeError):
                self.cleanup_scenario([exited] * 2, [None, *probes, absent], tick=1, expected_sleeps=2)
        with self.assertRaises(smoke_module.SmokeError):
            self.cleanup_scenario([exited] * 2, [None, denied, absent], tick=0.02, late=True, expected_sleeps=1)

    def test_denied_group_probe_cannot_extend_other_failures(self):
        exited = mock.Mock(si_pid=42)
        denied = PermissionError(errno.EPERM, "denied")
        absent = ProcessLookupError(errno.ESRCH, "gone")
        for name, exits, signals, platform in (
            ("other OS", [exited] * 2, [None, denied], "linux"),
            ("other errno", [exited] * 2, [None, PermissionError(errno.EACCES, "denied")], "darwin"),
            ("unknown", [exited] * 2, [None, OSError(errno.EIO, "unknown")], "darwin"),
            ("KILL group absent", [exited] * 2, [absent, denied], "darwin"),
            ("group reappeared", [exited] * 2, [absent, None], "darwin"),
            ("KILL denied", [exited] * 3, [denied, denied], "darwin"),
            ("TERM denied", [None] + [exited] * 3, [denied, None, denied], "darwin"),
            ("TERM group absent", [None, exited, exited], [absent, None, denied], "darwin"),
        ):
            with self.subTest(name=name), self.assertRaises(smoke_module.SmokeError):
                self.cleanup_scenario(exits, [*signals, absent], platform=platform, immediate=True)


_requires_opencode_processes = unittest.skipUnless(
    smoke_module._opencode_processes_supported(),
    "OpenCode CLI needs POSIX process groups and waitid with WNOWAIT (macOS Python 3.14)",
)


@unittest.skipUnless(os.name == "posix", "the fake CLI starts by its shebang line")
class FactoryPackageUpgradeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        patcher = mock.patch.object(smoke_module, "_fallback_launcher_env", return_value="not part of this test")
        patcher.start()
        self.addCleanup(patcher.stop)
        operators = mock.patch.object(smoke_module, "check_operators", return_value={"fixture": True})
        self.operator_checks = operators.start()
        self.addCleanup(operators.stop)

    def upgrade(self, target, bug="", *, old_version="0.14.11", old_marketplace="factory", install_only=False):
        cli = self.root / "cli"
        cli.write_text(_FAKE_CLI % (sys.executable, bug), encoding="utf-8")
        cli.chmod(0o755)
        launcher = {"plugins/factory/launcher/factory": _FAKE_LAUNCHER}
        new = write_test_zip(self.root / "new.zip", target=target, member_overrides=launcher)
        manifests = {package_factory.CODEX_PLUGIN}
        if target == "claude-code":
            manifests.add(package_factory.CLAUDE_PLUGIN)
        manifest = json.dumps({"name": "factory", "version": old_version}).encode()
        old = write_test_zip(
            self.root / "old.zip", target=target,
            member_overrides={**launcher, **dict.fromkeys(manifests, manifest)},
            metadata_overrides={"version": old_version},
            marketplace_name=old_marketplace,
            extra_members=[("plugins/factory/factory/removed_later.py", b"OLD = True\n")],
            omit={f"plugins/factory/skills/{name}/SKILL.md" for name in ("issue-refine", "knowledge-update")}
            | {"plugins/factory/factory/domain_knowledge.py", *package_factory.OPERATOR_PATHS}
            | {f"plugins/factory/{script}" for script in package_factory.OPERATOR_PATHS},
        )
        return smoke_module.smoke(new, target=target, codex_cli=str(cli), claude_cli=str(cli),
                                  upgrade_from=None if install_only else old)

    def test_update_replaces_the_old_release_for_both_targets(self):
        for target in package_factory.MARKETPLACE_TARGETS:
            with self.subTest(target):
                self.operator_checks.reset_mock()
                report = self.upgrade(target)
                self.assertEqual(report["result"], "isolated-upgrade-passed")
                install = report["install"]
                self.assertEqual(self.operator_checks.call_args_list, [
                    mock.call(mock.ANY, installed=False),
                    mock.call(Path(install["loaded_path"]), installed=True),
                ])
                before = install["upgrade"]["from"]
                self.assertEqual((before["version"], before["enabled"]), ("0.14.11", True))
                self.assertNotEqual(before["loaded_path"], install["loaded_path"])
                self.assertTrue(install["upgrade"]["previous_copy_remains"])
                if target == "claude-code":
                    self.assertTrue(before["update_command_replaced_files"])
                    self.assertIn("installedPath", before["update_command_output"])
                self.assertEqual(install["skills"], sorted(package_factory.SKILLS))
                self.assertEqual(install["fallback"], "not_exercised")
                self.assertTrue(report["environment"]["system"])

    def test_update_reinstalls_across_the_marketplace_rename(self):
        for target in package_factory.MARKETPLACE_TARGETS:
            with self.subTest(target):
                report = self.upgrade(target, old_version="0.17.4", old_marketplace="dark-factory")
                self.assertEqual(report["result"], "isolated-upgrade-passed")
                upgrade = report["install"]["upgrade"]
                self.assertEqual(upgrade["marketplace"], {
                    "name": "factory", "previous_name": "dark-factory",
                    "registered_again": True, "observed_from_cli": True,
                })
                self.assertEqual(upgrade["from"]["version"], "0.17.4")

    def test_a_rename_that_leaves_the_old_installation_fails(self):
        for target in package_factory.MARKETPLACE_TARGETS:
            for bug, message in (("old record stays", "2 Factory plugin records"),
                                 ("old marketplace stays", "old marketplace")):
                with self.subTest(target=target, bug=bug), self.assertRaisesRegex(smoke_module.SmokeError, message):
                    self.upgrade(target, bug, old_version="0.17.4", old_marketplace="dark-factory")

    def test_only_known_marketplace_names_are_accepted(self):
        for target in package_factory.MARKETPLACE_TARGETS:
            renamed = write_test_zip(self.root / "stale.zip", target=target, marketplace_name="dark-factory")
            with self.subTest(target=target), self.assertRaisesRegex(smoke_module.SmokeError, "marketplace"):
                smoke_module.inspect_package(renamed, target=target)
            self.assertEqual(
                smoke_module.inspect_previous_package(renamed, target=target)["marketplace"], "dark-factory")
            unknown = write_test_zip(self.root / "odd.zip", target=target, marketplace_name="--help")
            with self.subTest(target=target), self.assertRaisesRegex(smoke_module.SmokeError, "marketplace"):
                smoke_module.inspect_previous_package(unknown, target=target)

    def test_failed_updates_are_detected(self):
        for target in package_factory.MARKETPLACE_TARGETS:
            bugs = [("not updated", "version"), ("old files stay", "inventory differs"), ("disabled", "is not enabled"),
                    ("no enabled state", "no enabled state"), ("enabled is text", "no enabled state"),
                    ("enabled is null", "no enabled state"), ("two records", "2 Factory plugin records")]
            if target == "claude-code":
                bugs += [("other folder", "cannot be verified"), ("outside folder", "outside the temporary profile")]
            for bug, message in bugs:
                with self.subTest(target=target, bug=bug), self.assertRaisesRegex(smoke_module.SmokeError, message):
                    self.upgrade(target, bug)

    def opencode(self, *, upgrade=False, bug=""):
        cli = self.root / "opencode"
        cli.write_text(_FAKE_OPENCODE % (sys.executable, bug), encoding="utf-8")
        cli.chmod(0o755)
        launcher = {"plugins/factory/launcher/factory": _FAKE_LAUNCHER}
        new = write_test_zip(self.root / "new.zip", target="opencode", member_overrides=launcher)
        # Two different builds of the same version work even on the first OpenCode release.
        old = write_test_zip(self.root / "old.zip", target="opencode",
                             member_overrides={**launcher, "plugins/factory/factory/risk.py": b"old = 1\n"},
                             metadata_overrides={"source_commit": "2" * 40})
        return smoke_module.smoke(new, target="opencode", opencode_cli=str(cli), upgrade_from=old if upgrade else None)

    @_requires_opencode_processes
    def test_opencode_registers_and_switches_versioned_skill_sources(self):
        for upgrade in (False, True):
            with self.subTest(upgrade=upgrade):
                self.operator_checks.reset_mock()
                report = self.opencode(upgrade=upgrade)
                self.assertNotIn("SECRET-CLI-OUTPUT", json.dumps(report))
                self.assertEqual(report["result"], "isolated-upgrade-passed" if upgrade else "isolated-install-passed")
                install = report["install"]
                self.assertEqual(install["cli_visible_skills"], sorted(package_factory.OPENCODE_SKILLS))
                self.assertEqual(install["runner_identity"]["runner_sha256"], "a" * 64)
                loaded = Path(install["loaded_path"])
                self.assertEqual(self.operator_checks.call_args_list, [
                    mock.call(loaded.parents[1], installed=False), mock.call(loaded, installed=True),
                ])
                if upgrade:
                    self.assertTrue(install["upgrade"]["previous_copy_remains"])
                    self.assertTrue(install["upgrade"]["loaded_path_changed"])
                    self.assertEqual(install["upgrade"]["from"]["source_commit"], "2" * 40)
                    self.assertEqual(install["upgrade"]["rollback"], install["upgrade"]["from"])
                    self.assertEqual(install["upgrade"]["to"]["loaded_path"], install["loaded_path"])
                    self.assertEqual(install["upgrade"]["to"]["source_commit"], TEST_COMMIT)

    def assert_servers_reaped(self, count):
        pids = (self.root / "servers").read_text().splitlines()
        self.assertEqual(len(pids), count)
        for pid in pids:
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pid), 0)

    @_requires_opencode_processes
    def test_opencode_polls_one_server_per_registration_until_all_skills_match(self):
        install = self.opencode(upgrade=True, bug="delayed")["install"]
        upgrade = install["upgrade"]
        for record in (upgrade["from"], upgrade["to"], upgrade["rollback"], install):
            self.assertEqual(record["discovery_attempts"], 3)
            self.assertEqual(record["cli_visible_skills"], sorted(package_factory.OPENCODE_SKILLS))
        self.assert_servers_reaped(4)

    @_requires_opencode_processes
    def test_opencode_times_out_and_stops_the_server_during_startup_or_discovery(self):
        with mock.patch.object(smoke_module, "_OPENCODE_DISCOVERY_SECONDS", 1):
            for count, bug in enumerate(("no readiness", "blocked", "missing"), start=1):
                with self.subTest(bug=bug), self.assertRaisesRegex(smoke_module.SmokeError, "timed out"):
                    self.opencode(upgrade=True, bug=bug)
                self.assert_servers_reaped(count)
        self.operator_checks.assert_not_called()

    @_requires_opencode_processes
    def test_opencode_rejects_wrong_version_and_incorrect_skill_registrations(self):
        for bug in ("version", "stale", "duplicate", "disabled", "content", "description", "path",
                    "name", "error", "whitespace", "unknown", "bad partial", "malformed", "address",
                    "early exit", "server died", "duplicate field", "rollback", "restore"):
            with self.subTest(bug=bug):
                with self.assertRaises(smoke_module.SmokeError) as caught:
                    self.opencode(upgrade=True, bug=bug)
                self.assertNotIn("SECRET-CLI-OUTPUT", str(caught.exception))
        self.operator_checks.assert_not_called()

    def test_opencode_does_not_start_under_an_existing_project_configuration(self):
        (self.root / "opencode.jsonc").write_text("{}", encoding="utf-8")
        home = self.root / "home"
        home.mkdir()
        with (
            mock.patch.object(smoke_module, "_run") as run,
            mock.patch.object(smoke_module.subprocess, "Popen", side_effect=AssertionError) as popen,
        ):
            with self.assertRaisesRegex(smoke_module.SmokeError, "outside project configuration"):
                smoke_module._install_opencode("opencode", self.root, home, self.root, {}, None)
            run.assert_not_called()
            popen.assert_not_called()

    @_requires_opencode_processes
    def test_failed_operator_check_fails_the_installation(self):
        self.operator_checks.side_effect = [{"ok": True}, ValueError("operator failed")]
        with self.assertRaisesRegex(smoke_module.SmokeError, "operator smoke failed"):
            self.opencode()

    def test_new_installation_needs_an_explicit_enabled_state(self):
        for target in package_factory.MARKETPLACE_TARGETS:
            for bug in ("no enabled state", "enabled is text", "enabled is null"):
                with self.subTest(target=target, bug=bug), self.assertRaisesRegex(
                    smoke_module.SmokeError, "no enabled state in the CLI response"
                ):
                    self.upgrade(target, bug, install_only=True)
            self.assertEqual(self.upgrade(target, install_only=True)["result"], "isolated-install-passed")

    def test_previous_package_must_be_another_intact_release(self):
        for target in package_factory.MARKETPLACE_TARGETS:
            report = self.upgrade(target, old_version=package_factory.VERSION)["install"]
            self.assertTrue(report["upgrade"]["same_version"])
            self.assertFalse(report["upgrade"]["loaded_path_changed"])
            if target == "claude-code":
                # The update command reports success without replacing the files.
                self.assertFalse(report["upgrade"]["from"]["update_command_replaced_files"])
        with self.assertRaisesRegex(smoke_module.SmokeError, "found 0"):
            self.upgrade("codex", "not updated", old_version=package_factory.VERSION)
        # One file differs, or none does: neither may pass as an update when nothing was replaced.
        cli = self.root / "cli"
        for target in package_factory.MARKETPLACE_TARGETS:
            for bug, note, message in (("not updated", b"x = 1\n", "bytes|inventory"), ("", None, "same plugin files")):
                cli.write_text(_FAKE_CLI % (sys.executable, bug), encoding="utf-8")
                launcher = {"plugins/factory/launcher/factory": _FAKE_LAUNCHER}
                changed = {"plugins/factory/factory/risk.py": note} if note else {}
                new = write_test_zip(self.root / "one-new.zip", target=target, member_overrides=launcher)
                old = write_test_zip(self.root / "one-old.zip", target=target,
                                     member_overrides={**launcher, **changed, "README.md": b"older\n"})
                # Keep the stand-in from reinstalling, as a CLI with a stale cache would.
                if target == "claude-code":
                    cli.write_text(cli.read_text().replace('data.pop("path")', "pass").replace(
                        'shutil.rmtree(data["path"])', "pass"), encoding="utf-8")
                with self.subTest(target=target, message=message), self.assertRaisesRegex(
                    smoke_module.SmokeError, message
                ):
                    smoke_module.smoke(new, target=target, codex_cli=str(cli), claude_cli=str(cli), upgrade_from=old)
        self.upgrade("codex")  # writes new.zip and old.zip again
        with self.assertRaisesRegex(smoke_module.SmokeError, "build other than"):
            smoke_module.smoke(self.root / "new.zip", target="codex", upgrade_from=self.root / "new.zip")
        with self.assertRaisesRegex(smoke_module.SmokeError, "older release"):
            self.upgrade("codex", old_version="9.9.9")
        with self.assertRaisesRegex(smoke_module.SmokeError, "static-only"):
            smoke_module.smoke(self.root / "new.zip", target="codex", static_only=True, upgrade_from=self.root / "old.zip")
        old = write_test_zip(self.root / "bad.zip", metadata_overrides={"version": "0.14.11", "zip_sha256": "0" * 64})
        with self.assertRaisesRegex(smoke_module.SmokeError, "SHA-256"):
            smoke_module.inspect_previous_package(old, target="codex")


class FactoryPackageSmokeTests(unittest.TestCase):
    def test_all_targets_require_both_operator_paths_and_matching_copies(self):
        with tempfile.TemporaryDirectory() as temporary:
            for target in package_factory.TARGETS:
                for source in package_factory.OPERATOR_PATHS:
                    installed = f"plugins/factory/{source}"
                    for path in (source, installed):
                        with self.subTest(target=target, path=path):
                            archive = write_test_zip(Path(temporary) / "test.zip", target=target, omit={path})
                            with self.assertRaisesRegex(smoke_module.SmokeError, "missing required"):
                                smoke_module.inspect_package(archive, target=target)
                    archive = write_test_zip(Path(temporary) / "test.zip", target=target,
                                             member_overrides={installed: b"PLUGIN_ROOT = ROOT.parent\n"})
                    with self.assertRaisesRegex(smoke_module.SmokeError, "operator differs"):
                        smoke_module.inspect_package(archive, target=target)

    def test_license_is_required_in_new_packages_but_not_in_an_older_opencode_build(self):
        with tempfile.TemporaryDirectory() as temporary:
            for omitted in ("LICENSE", "plugins/factory/LICENSE"):
                archive = write_test_zip(Path(temporary) / "test.zip", target="opencode", omit={omitted})
                with self.assertRaisesRegex(smoke_module.SmokeError, "missing required package members"):
                    smoke_module.inspect_package(archive, target="opencode")
                smoke_module.inspect_previous_package(archive, target="opencode")

    def test_older_opencode_build_with_the_launcher_in_bin_is_only_an_upgrade_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            archive = write_test_zip(Path(temporary) / "test.zip", target="opencode", launcher_dir="bin")
            with self.assertRaisesRegex(smoke_module.SmokeError, "missing required package members"):
                smoke_module.inspect_package(archive, target="opencode")
            smoke_module.inspect_previous_package(archive, target="opencode")

    def test_opencode_static_layout_and_upgrade_source_are_checked_before_execution(self):
        with tempfile.TemporaryDirectory() as temporary, mock.patch.object(smoke_module, "check_operators") as check:
            path = Path(temporary) / "opencode.zip"
            report = smoke_module.smoke(write_test_zip(path, target="opencode"), target="opencode", static_only=True)
            self.assertEqual(report["skills"], list(package_factory.OPENCODE_SKILLS))
            check.assert_not_called()
            cases = [
                {"extra_members": [(name, b"{}")]} for name in (
                    package_factory.CODEX_MARKETPLACE, package_factory.CLAUDE_MARKETPLACE,
                    package_factory.CLAUDE_PLUGIN, "plugins/factory/skills/extra.md",
                    "plugins/factory/skills/status/SKILL.md",
                )
            ] + [
                {"omit": {"plugins/factory/skills/factory-start/SKILL.md"}},
                {"member_overrides": {"plugins/factory/skills/factory-start/SKILL.md": b"---\nname: start\n---\n"}},
                {"member_overrides": {package_factory.CODEX_PLUGIN: b'{"name":"factory","version":"0.0.1"}'}},
            ]
            for case in cases:
                with self.subTest(case=case):
                    archive = write_test_zip(path, target="opencode", **case)
                    for inspect in (smoke_module.inspect_package, smoke_module.inspect_previous_package):
                        with self.assertRaises(smoke_module.SmokeError):
                            inspect(archive, target="opencode")

    def test_file_modes_are_compared_only_where_they_exist(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = smoke_module.inspect_package(write_test_zip(Path(temporary) / "factory.zip"), target="codex")
            plugin = smoke_module.extract_validated(package, Path(temporary) / "out") / "plugins/factory"
            changed = plugin / "factory/risk.py"
            changed.chmod(0o600)
            if os.name == "posix":
                with self.assertRaisesRegex(smoke_module.SmokeError, "mode differ"):
                    smoke_module.verify_loaded_payload(package, plugin)
            with mock.patch.object(smoke_module, "_checks_file_modes", return_value=False):
                smoke_module.verify_loaded_payload(package, plugin)
                changed.write_bytes(b"changed")
                with self.assertRaisesRegex(smoke_module.SmokeError, "bytes"):
                    smoke_module.verify_loaded_payload(package, plugin)

    def test_listed_skills_match_whole_names(self):
        names = sorted(smoke_module.SKILLS)
        self.assertEqual(smoke_module._listed_skills("Skills: " + ", ".join(names)), names)
        without_issue = ", ".join(name for name in names if name != "issue")
        self.assertIn("issue-refine", without_issue)
        self.assertNotIn("issue", smoke_module._listed_skills(without_issue))

    def test_reads_native_cli_install_and_enabled_shapes(self):
        codex_listing = {
            "installed": [{
                "pluginId": "factory@factory",
                "name": "factory",
                "marketplaceName": "factory",
                "version": package_factory.VERSION,
                "enabled": True,
            }],
            "available": [],
        }
        claude_listing = [{
            "id": "factory@factory",
            "version": package_factory.VERSION,
            "enabled": True,
            "installPath": "/tmp/claude/factory",
        }]
        self.assertTrue(smoke_module._plugin_enabled(codex_listing))
        self.assertTrue(smoke_module._plugin_enabled(claude_listing))
        self.assertEqual(
            smoke_module._reported_install_path(smoke_module._factory_plugin_record(claude_listing)),
            Path("/tmp/claude/factory"),
        )

    def test_accepts_valid_package_and_extracts_only_after_inspection(self):
        with tempfile.TemporaryDirectory() as temporary:
            archive = write_test_zip(Path(temporary) / "factory.zip")
            report = smoke_module.smoke(archive, target="codex", expected_source_commit=TEST_COMMIT, static_only=True)
            self.assertEqual(report["result"], "static-validation-passed")
            self.assertEqual(report["skills"], list(package_factory.SKILLS))
            package = smoke_module.inspect_package(archive, target="codex")
            members = {member["path"] for member in package["members"]}
            self.assertIn("docs/business-rules.md", members)
            self.assertIn("docs/change-risk.md", members)
            self.assertIn("docs/clarification.md", members)
            self.assertIn("docs/lean.md", members)
            self.assertIn("formal/ChangeRisk.lean", members)
            self.assertIn("formal/StageGate.lean", members)
            self.assertIn("formal/FutureRoot.lean", members)
            self.assertIn("formal/lakefile.toml", members)
            self.assertIn("formal/self_host_policy_vectors.json", members)
            self.assertIn("formal/runtime_order_model.py", members)
            self.assertIn("tests/test_lean.py", members)
            self.assertIn("plugins/factory/factory/clarification.py", members)
            self.assertIn("plugins/factory/factory/risk.py", members)
            self.assertIn("docs/evidence-learning.md", members)
            self.assertIn("docs/self-hosting.md", members)
            self.assertIn("docs/self-host-migration.md", members)
            self.assertNotIn("README-ja.md", members)
            self.assertIn("(docs/business-rules.md)", package["contents"]["README.md"].decode("utf-8"))
            self.assertIn("(docs/change-risk.md)", package["contents"]["README.md"].decode("utf-8"))
            self.assertIn("(docs/clarification.md)", package["contents"]["README.md"].decode("utf-8"))
            self.assertIn("(docs/evidence-learning.md)", package["contents"]["README.md"].decode("utf-8"))
            self.assertIn("(docs/self-hosting.md)", package["contents"]["README.md"].decode("utf-8"))
            self.assertIn("(docs/self-host-migration.md)", package["contents"]["README.md"].decode("utf-8"))
            destination = Path(temporary) / "extract"
            smoke_module.extract_validated(package, destination)
            self.assertTrue((destination / "plugins/factory/launcher/factory").exists())
            self.assertTrue((destination / "docs/business-rules.md").is_file())
            self.assertTrue((destination / "docs/change-risk.md").is_file())
            self.assertTrue((destination / "docs/clarification.md").is_file())
            self.assertTrue((destination / "formal/ChangeRisk.lean").is_file())
            self.assertTrue((destination / "formal/StageGate.lean").is_file())
            self.assertTrue((destination / "formal/self_host_policy_vectors.json").is_file())
            self.assertTrue((destination / "plugins/factory/factory/clarification.py").is_file())
            self.assertTrue((destination / "plugins/factory/factory/risk.py").is_file())
            self.assertTrue((destination / "docs/evidence-learning.md").is_file())
            self.assertEqual(
                sorted(path.parent.name for path in (destination / "plugins/factory/skills").glob("*/SKILL.md")),
                sorted(package_factory.SKILLS),
            )
            self.assertEqual(
                smoke_module.verify_loaded_payload(package, destination / "plugins/factory"),
                len(package["members"]) - len([member for member in package["members"] if not member["path"].startswith("plugins/factory/")]),
            )

    def test_accepts_claude_package_with_shared_launcher_identity_manifest(self):
        with tempfile.TemporaryDirectory() as temporary:
            archive = write_test_zip(Path(temporary) / "factory-claude.zip", target="claude-code")
            package = smoke_module.inspect_package(archive, target="claude-code", expected_source_commit=TEST_COMMIT)
            names = {member["path"] for member in package["members"]}
            self.assertIn(package_factory.CODEX_PLUGIN, names)
            self.assertIn(package_factory.CLAUDE_PLUGIN, names)
            self.assertIn("docs/business-rules.md", names)
            self.assertIn("docs/change-risk.md", names)
            self.assertIn("docs/clarification.md", names)
            self.assertIn("docs/lean.md", names)
            self.assertIn("formal/ChangeRisk.lean", names)
            self.assertIn("formal/StageGate.lean", names)
            self.assertIn("formal/FutureRoot.lean", names)
            self.assertIn("formal/lakefile.toml", names)
            self.assertIn("formal/self_host_policy_vectors.json", names)
            self.assertIn("formal/runtime_order_model.py", names)
            self.assertIn("tests/test_lean.py", names)
            self.assertIn("plugins/factory/factory/clarification.py", names)
            self.assertIn("plugins/factory/factory/risk.py", names)
            self.assertIn("docs/evidence-learning.md", names)
            self.assertIn("docs/self-hosting.md", names)
            self.assertIn("docs/self-host-migration.md", names)
            self.assertIn("(docs/business-rules.md)", package["contents"]["README.md"].decode("utf-8"))
            self.assertIn("(docs/change-risk.md)", package["contents"]["README.md"].decode("utf-8"))
            self.assertIn("(docs/clarification.md)", package["contents"]["README.md"].decode("utf-8"))
            self.assertIn("(docs/evidence-learning.md)", package["contents"]["README.md"].decode("utf-8"))
            self.assertIn("(docs/self-hosting.md)", package["contents"]["README.md"].decode("utf-8"))
            self.assertIn("(docs/self-host-migration.md)", package["contents"]["README.md"].decode("utf-8"))

    def test_accepts_japanese_readme_and_its_guides_for_all_targets(self):
        with tempfile.TemporaryDirectory() as temporary:
            for target in package_factory.TARGETS:
                with self.subTest(target=target):
                    archive = write_test_zip(
                        Path(temporary) / f"factory-{target}.zip",
                        target=target,
                        japanese_navigation=True,
                    )
                    package = smoke_module.inspect_package(archive, target=target)
                    members = {member["path"] for member in package["members"]}
                    self.assertIn("README-ja.md", members)
                    self.assertIn("docs/japanese-only.md", members)
                    self.assertIn('<a href="README-ja.md">', package["contents"]["README.md"].decode("utf-8"))
                    self.assertIn('<a href="README.md">', package["contents"]["README-ja.md"].decode("utf-8"))

    def test_rejects_japanese_readme_and_guide_gaps(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing_readme = write_test_zip(
                Path(temporary) / "missing-readme-ja.zip",
                japanese_navigation=True,
                include_japanese_readme=False,
            )
            with self.assertRaisesRegex(smoke_module.SmokeError, "README-ja.md is missing"):
                smoke_module.inspect_package(missing_readme, target="codex")

            missing_reverse_link = write_test_zip(
                Path(temporary) / "missing-reverse-link.zip",
                japanese_navigation=True,
                reverse_language_link=False,
            )
            with self.assertRaisesRegex(smoke_module.SmokeError, "must include the English README language link"):
                smoke_module.inspect_package(missing_reverse_link, target="codex")

            for module in ("codekb", "domain_knowledge", "issue_refine", "queue_dispatch"):
                with self.subTest(module=module):
                    missing_module = write_test_zip(
                        Path(temporary) / f"missing-{module}.zip",
                        omit={f"plugins/factory/factory/{module}.py"},
                    )
                    with self.assertRaisesRegex(smoke_module.SmokeError, "missing required"):
                        smoke_module.inspect_package(missing_module, target="codex")

            missing_guide = write_test_zip(
                Path(temporary) / "missing-japanese-guide.zip",
                japanese_navigation=True,
                include_japanese_guide=False,
            )
            with self.assertRaisesRegex(smoke_module.SmokeError, "README links to missing packaged guides"):
                smoke_module.inspect_package(missing_guide, target="codex")

    def test_rejects_unlinked_japanese_readme_for_all_targets(self):
        with tempfile.TemporaryDirectory() as temporary:
            for target in package_factory.TARGETS:
                with self.subTest(target=target):
                    archive = write_test_zip(
                        Path(temporary) / f"unlinked-{target}.zip",
                        target=target,
                        extra_members=[("README-ja.md", b"# Japanese\n")],
                    )
                    with self.assertRaisesRegex(
                        smoke_module.SmokeError,
                        "README-ja.md is included without the English README language link",
                    ):
                        smoke_module.inspect_package(archive, target=target)

    def test_rejects_unsafe_and_collision_paths_before_extraction(self):
        cases = [
            ([ ("../outside", b"x") ], None, "traversal"),
            ([ ("/absolute", b"x") ], None, "absolute"),
            ([ ("plugins/factory/CON.txt", b"x") ], None, "reserved"),
            ([ ("plugins/factory/bad:name.py", b"x") ], None, "invalid character"),
            ([ ("plugins/factory/bad./x", b"x") ], None, "trailing"),
            ([ ("Case/Item.txt", b"x"), ("case/Other.txt", b"x") ], None, "casefold"),
            ([ ("unicode/café.txt", b"x"), ("unicode/cafe\u0301.txt", b"x") ], None, "Unicode"),
        ]
        with tempfile.TemporaryDirectory() as temporary:
            for index, (extra, duplicate, _) in enumerate(cases):
                with self.subTest(index=index):
                    archive = write_test_zip(Path(temporary) / f"bad-{index}.zip", extra_members=extra)
                    with mock.patch.object(smoke_module, "extract_validated") as extract:
                        with self.assertRaises(smoke_module.SmokeError):
                            smoke_module.smoke(archive, target="codex")
                        extract.assert_not_called()
            exact_duplicate = write_test_zip(
                Path(temporary) / "duplicate.zip", duplicate="plugins/factory/duplicate.txt"
            )
            with mock.patch.object(smoke_module, "extract_validated") as extract:
                with self.assertRaises(smoke_module.SmokeError):
                    smoke_module.smoke(exact_duplicate, target="codex")
                extract.assert_not_called()

    def test_rejects_missing_manifests_changed_zip_and_wrong_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            missing = write_test_zip(
                root / "missing.zip", omit={package_factory.CODEX_MARKETPLACE}
            )
            with self.assertRaisesRegex(smoke_module.SmokeError, "missing required"):
                smoke_module.inspect_package(missing, target="codex")

            missing_guide = write_test_zip(
                root / "missing-guide.zip", omit={"docs/change-risk.md"}
            )
            with self.assertRaisesRegex(smoke_module.SmokeError, "README links to missing packaged guides"):
                smoke_module.inspect_package(missing_guide, target="codex")

            missing_self_host_guide = write_test_zip(
                root / "missing-self-host-guide.zip", omit={"docs/self-host-migration.md"}
            )
            with self.assertRaisesRegex(smoke_module.SmokeError, "README links to missing packaged guides"):
                smoke_module.inspect_package(missing_self_host_guide, target="codex")

            missing_stage_gate = write_test_zip(
                root / "missing-stage-gate.zip", omit={"formal/StageGate.lean"}
            )
            with self.assertRaisesRegex(smoke_module.SmokeError, "Lean roots declared"):
                smoke_module.inspect_package(missing_stage_gate, target="codex")

            missing_mandatory_root = write_test_zip(
                root / "missing-mandatory-root.zip",
                member_overrides={
                    "formal/lakefile.toml": _TEST_LAKEFILE.replace(
                        b'"SelfHostPolicy", "StageGate", ', b'"SelfHostPolicy", '
                    )
                },
            )
            with self.assertRaisesRegex(smoke_module.SmokeError, "omits mandatory Lean roots.*StageGate"):
                smoke_module.inspect_package(missing_mandatory_root, target="codex")

            missing_vectors = write_test_zip(
                root / "missing-vectors.zip", omit={"formal/self_host_policy_vectors.json"}
            )
            with self.assertRaisesRegex(smoke_module.SmokeError, "missing required"):
                smoke_module.inspect_package(missing_vectors, target="codex")

            wrong_target = write_test_zip(
                root / "wrong-target.zip", metadata_overrides={"target": "claude-code"}
            )
            with self.assertRaisesRegex(smoke_module.SmokeError, "target"):
                smoke_module.inspect_package(wrong_target, target="codex")

            wrong_source = write_test_zip(root / "wrong-source.zip")
            with self.assertRaisesRegex(smoke_module.SmokeError, "expected commit"):
                smoke_module.inspect_package(wrong_source, target="codex", expected_source_commit="2" * 40)

            modified = write_test_zip(root / "modified.zip")
            with modified.open("ab") as stream:
                stream.write(b"changed")
            with self.assertRaisesRegex(smoke_module.SmokeError, "SHA-256"):
                smoke_module.inspect_package(modified, target="codex")


class EnvironmentProbeTests(unittest.TestCase):
    def test_git_from_the_current_directory_is_never_run(self):
        # On Windows shutil.which returns such a match as a relative path. An
        # absolute PATH entry for the same directory returns an absolute one.
        here = Path.cwd()
        for found in (".\\git.EXE", "./git", None, str(here / "git"), str(here / "tests" / ".." / "git.EXE")):
            with self.subTest(found), mock.patch.object(smoke_module.shutil, "which", return_value=found), \
                 mock.patch.object(smoke_module.subprocess, "run") as run:
                self.assertIsNone(smoke_module._environment()["git"])
                run.assert_not_called()
        with tempfile.TemporaryDirectory() as elsewhere:
            found = str(Path(elsewhere) / "git")
            answer = subprocess.CompletedProcess([found, "--version"], 0, stdout="git version 2.50.0\n")
            with mock.patch.object(smoke_module.shutil, "which", return_value=found), \
                 mock.patch.object(smoke_module.subprocess, "run", return_value=answer) as run:
                self.assertEqual(smoke_module._environment()["git"], "git version 2.50.0")
            self.assertEqual(run.call_args.args[0], [found, "--version"])


if __name__ == "__main__":
    unittest.main()
