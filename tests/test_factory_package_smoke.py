from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest import mock

from scripts import factory_package_smoke as smoke_module
from scripts import package_factory


TEST_COMMIT = "1" * 40


def write_test_zip(
    path: Path,
    *,
    target: str = "codex",
    extra_members: list[tuple[str, bytes]] | None = None,
    duplicate: str | None = None,
    omit: set[str] | None = None,
    metadata_overrides: dict[str, object] | None = None,
) -> Path:
    marketplace_path = package_factory.CODEX_MARKETPLACE if target == "codex" else package_factory.CLAUDE_MARKETPLACE
    plugin_path = package_factory.CODEX_PLUGIN if target == "codex" else package_factory.CLAUDE_PLUGIN
    marketplace = (
        {"name": "dark-factory", "plugins": [{"name": "factory", "source": {"source": "local", "path": "./plugins/factory"}}]}
        if target == "codex"
        else {
            "name": "dark-factory",
            "owner": {"name": "Test Maintainers"},
            "plugins": [{"name": "factory", "source": "./plugins/factory", "version": "0.14.0"}],
        }
    )
    plugin = (
        {"$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json", "name": "factory", "version": "0.14.0", "description": "Test Factory."}
        if target == "codex"
        else {"name": "factory", "version": "0.14.0", "description": "Test Factory."}
    )
    runtime_plugin = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": "factory",
        "version": "0.14.0",
        "description": "Test Factory.",
    }
    members: dict[str, tuple[bytes, str]] = {
        marketplace_path: (json.dumps(marketplace).encode(), "100644"),
        plugin_path: (json.dumps(plugin).encode(), "100644"),
        "README.md": (
            b"[Business rules](docs/business-rules.md)\n"
            b"[Change risk](docs/change-risk.md)\n"
            b"[Clarification](docs/clarification.md)\n"
            b"[Evidence learning](docs/evidence-learning.md)\n",
            "100644",
        ),
        "docs/business-rules.md": (b"# Business rules\n", "100644"),
        "docs/change-risk.md": (b"# Change risk\n", "100644"),
        "docs/clarification.md": (b"# Clarification\n", "100644"),
        "docs/evidence-learning.md": (b"# Evidence learning\n", "100644"),
        "docs/lean.md": (b"# Lean\n", "100644"),
        "formal/ChangeRisk.lean": (b"theorem t : True := by trivial\n", "100644"),
        "formal/lakefile.toml": (b'name = "FactoryFormal"\n', "100644"),
        "plugins/factory/bin/factory": (b"#!/usr/bin/env python3\nprint('factory')\n", "100755"),
        "plugins/factory/factory/__init__.py": (b"\n", "100644"),
        "plugins/factory/factory/__main__.py": (b"\n", "100644"),
        "plugins/factory/factory/clarification.py": (b"VALUE = 'clarification'\n", "100644"),
        "plugins/factory/factory/risk.py": (b"VALUE = 'risk'\n", "100644"),
    }
    members[package_factory.CODEX_PLUGIN] = (json.dumps(runtime_plugin).encode(), "100644")
    for skill in package_factory.SKILLS:
        members[f"plugins/factory/skills/{skill}/SKILL.md"] = (
            f"---\nname: {skill}\ndescription: test.\n---\n".encode(),
            "100644",
        )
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
        "version": "0.14.0",
        "source_commit": TEST_COMMIT,
        "zip_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "members": records,
    }
    metadata.update(metadata_overrides or {})
    path.with_suffix(path.suffix + ".provenance.json").write_bytes(package_factory._canonical_json(metadata))
    return path


class FactoryPackageSmokeTests(unittest.TestCase):
    def test_reads_native_cli_install_and_enabled_shapes(self):
        codex_listing = {
            "installed": [{
                "pluginId": "factory@dark-factory",
                "name": "factory",
                "marketplaceName": "dark-factory",
                "version": "0.14.0",
                "enabled": True,
            }],
            "available": [],
        }
        claude_listing = [{
            "id": "factory@dark-factory",
            "version": "0.14.0",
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
            self.assertIn("formal/lakefile.toml", members)
            self.assertIn("plugins/factory/factory/clarification.py", members)
            self.assertIn("plugins/factory/factory/risk.py", members)
            self.assertIn("docs/evidence-learning.md", members)
            self.assertIn("(docs/business-rules.md)", package["contents"]["README.md"].decode("utf-8"))
            self.assertIn("(docs/change-risk.md)", package["contents"]["README.md"].decode("utf-8"))
            self.assertIn("(docs/clarification.md)", package["contents"]["README.md"].decode("utf-8"))
            self.assertIn("(docs/evidence-learning.md)", package["contents"]["README.md"].decode("utf-8"))
            destination = Path(temporary) / "extract"
            smoke_module.extract_validated(package, destination)
            self.assertTrue((destination / "plugins/factory/bin/factory").exists())
            self.assertTrue((destination / "docs/business-rules.md").is_file())
            self.assertTrue((destination / "docs/change-risk.md").is_file())
            self.assertTrue((destination / "docs/clarification.md").is_file())
            self.assertTrue((destination / "formal/ChangeRisk.lean").is_file())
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
            self.assertIn("formal/lakefile.toml", names)
            self.assertIn("plugins/factory/factory/clarification.py", names)
            self.assertIn("plugins/factory/factory/risk.py", names)
            self.assertIn("docs/evidence-learning.md", names)
            self.assertIn("(docs/business-rules.md)", package["contents"]["README.md"].decode("utf-8"))
            self.assertIn("(docs/change-risk.md)", package["contents"]["README.md"].decode("utf-8"))
            self.assertIn("(docs/clarification.md)", package["contents"]["README.md"].decode("utf-8"))
            self.assertIn("(docs/evidence-learning.md)", package["contents"]["README.md"].decode("utf-8"))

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
            with self.assertRaisesRegex(smoke_module.SmokeError, "missing required"):
                smoke_module.inspect_package(missing_guide, target="codex")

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


if __name__ == "__main__":
    unittest.main()
