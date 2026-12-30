from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts import package_factory


def create_fixture_repository(
    root: Path,
    *,
    japanese_navigation: bool = False,
    include_japanese_readme: bool = True,
    reverse_language_link: bool = True,
    include_japanese_guide: bool = True,
) -> str:
    """Create a tiny clean source tree with every required committed input."""
    english_readme = (
        "[Business rules](docs/business-rules.md)\n"
        "[Change risk](docs/change-risk.md)\n"
        "[Clarification](docs/clarification.md)\n"
        "[Evidence learning](docs/evidence-learning.md)\n"
        "[Self-hosting](docs/self-hosting.md)\n"
        "[Self-host migration](docs/self-host-migration.md)\n"
    )
    if japanese_navigation:
        english_readme += '<a href="README-ja.md">日本語版</a>\n'
    files = {
        ".agents/plugins/marketplace.json": json.dumps({
            "name": "dark-factory",
            "plugins": [{"name": "factory", "source": {"source": "local", "path": "./plugins/factory"}}],
        }),
        ".claude-plugin/marketplace.json": json.dumps({
            "name": "dark-factory",
            "owner": {"name": "Test Maintainers"},
            "plugins": [{"name": "factory", "source": "./plugins/factory", "version": package_factory.VERSION}],
        }),
        "plugins/factory/plugin.json": json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "factory",
            "version": package_factory.VERSION,
            "description": "Test Factory plugin.",
        }),
        "plugins/factory/.claude-plugin/plugin.json": json.dumps({
            "name": "factory", "version": package_factory.VERSION, "description": "Test Factory plugin."
        }),
        "plugins/factory/bin/factory": "#!/usr/bin/env python3\nprint('factory')\n",
        "README.md": english_readme,
        "docs/acceptance.md": "Acceptance\n",
        "docs/business-rules.md": "# Business rules\n",
        "docs/change-risk.md": "# Change risk\n",
        "docs/clarification.md": "# Clarification\n",
        "docs/delivery.md": "Delivery\n",
        "docs/codekb.md": "CodeKB\n",
        "docs/domain-workflow.md": "Domain workflow\n",
        "docs/evidence-learning.md": "# Evidence learning\n",
        "docs/verification.md": "Verification\n",
        "docs/lean.md": "Lean\n",
        "docs/self-hosting.md": "Self-hosting\n",
        "docs/self-host-migration.md": "Self-host migration\n",
        "formal/OrderInvariant.lean": "theorem t : True := by trivial\n",
        "formal/OrderModel.lean": "theorem t : True := by trivial\n",
        "formal/BusinessRules.lean": "theorem t : True := by trivial\n",
        "formal/ChangeRisk.lean": "theorem t : True := by trivial\n",
        "formal/RecipeApproval.lean": "theorem t : True := by trivial\n",
        "formal/ReviewVerdicts.lean": "theorem t : True := by trivial\n",
        "formal/SelfHostPolicy.lean": "theorem t : True := by trivial\n",
        "formal/lakefile.toml": (
            'name = "FactoryFormal"\n'
            '[[lean_lib]]\nname = "FactoryFormal"\nroots = [\n'
            '  "OrderModel", "OrderInvariant", "RecipeApproval", "ReviewVerdicts",\n'
            '  "SelfHostPolicy", "StageGate", "BusinessRules", "ChangeRisk", "FutureRoot"\n]\n'
        ),
        "formal/lean-toolchain": "leanprover/lean4:v4.12.0\n",
        "formal/runtime_order_model.py": "VALUE = True\n",
        "formal/self_host_policy_vectors.json": '{"schema_version": 1}\n',
        "formal/StageGate.lean": "theorem t : True := by trivial\n",
        "formal/FutureRoot.lean": "theorem t : True := by trivial\n",
        "tests/test_lean.py": "import unittest\n",
        "plugins/factory/factory/__init__.py": "\n",
        "plugins/factory/factory/__main__.py": "\n",
        "plugins/factory/factory/business_rules.py": "VALUE = 'business-rules'\n",
        "plugins/factory/factory/clarification.py": "VALUE = 'clarification'\n",
        "plugins/factory/factory/codekb.py": "VALUE = 'codekb'\n",
        "plugins/factory/factory/codekb_draft.py": "VALUE = 'codekb_draft'\n",
        "plugins/factory/factory/storage.py": "VALUE = 'storage'\n",
        "plugins/factory/factory/conditions.py": "VALUE = 'conditions'\n",
        "plugins/factory/factory/expectations.py": "VALUE = 'expectations'\n",
        "plugins/factory/factory/improvements.py": "VALUE = 'improvements'\n",
        "plugins/factory/factory/interventions.py": "VALUE = 'interventions'\n",
        "plugins/factory/factory/knowledge_trace.py": "VALUE = 'knowledge_trace'\n",
        "plugins/factory/factory/retrospective.py": "VALUE = 'retrospective'\n",
        "plugins/factory/factory/split_trace.py": "VALUE = 'split_trace'\n",
        "plugins/factory/factory/domain_knowledge.py": "VALUE = 'domain'\n",
        "plugins/factory/factory/issue_refine.py": "VALUE = 'refine'\n",
        "plugins/factory/factory/queue_dispatch.py": "VALUE = 'queue'\n",
        "plugins/factory/factory/cli.py": "VALUE = 12\n",
        "plugins/factory/factory/evidence_learning.py": "VALUE = 'evidence-learning'\n",
        "plugins/factory/factory/risk.py": "VALUE = 'risk'\n",
    }
    if japanese_navigation and include_japanese_readme:
        japanese_readme = "# 日本語\n"
        if reverse_language_link:
            japanese_readme += '<a href="README.md">English version</a>\n'
        japanese_readme += "[日本語ガイド](docs/japanese-only.md)\n"
        files["README-ja.md"] = japanese_readme
        if include_japanese_guide:
            files["docs/japanese-only.md"] = "# 日本語ガイド\n"
    for operator in package_factory.OPERATOR_PATHS:
        files[operator] = (
            f"# {operator}\nfrom pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n"
            'PLUGIN_ROOT = ROOT / "plugins" / "factory"\n'
        )
    for skill in package_factory.SKILLS:
        files[f"plugins/factory/skills/{skill}/SKILL.md"] = (
            f"---\nname: {skill}\ndescription: Test skill.\n---\n\n"
            "For Claude Code, use the expanded `${CLAUDE_PLUGIN_ROOT}` as the plugin root. For Codex, "
            "resolve the absolute path of this loaded `SKILL.md` and use `Path(skill_md).resolve().parents[2]`. "
            "Never skip a gate.\n"
        )
    for relative, body in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        if relative == "plugins/factory/bin/factory":
            path.chmod(0o755)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Factory Tests"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "factory-tests@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "test source"], check=True)
    return subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


class PackageFactoryTests(unittest.TestCase):
    def test_rejects_formal_lakefile_that_omits_a_required_root(self):
        lakefile = (
            b'[[lean_lib]]\nname = "FactoryFormal"\nroots = ['
            b'"OrderModel", "OrderInvariant", "RecipeApproval", "ReviewVerdicts", '
            b'"SelfHostPolicy", "BusinessRules", "ChangeRisk"]\n'
        )
        with self.assertRaisesRegex(package_factory.PackageError, "omits mandatory Lean roots.*StageGate"):
            package_factory._formal_library_paths(lakefile)

    def test_builds_reproducible_target_zips_from_committed_blobs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "repo"
            root.mkdir()
            commit = create_fixture_repository(root)
            output_dir = Path(temporary) / "output"
            output_dir.mkdir()

            codex = package_factory.build(
                output_dir / "factory-codex.zip",
                target="codex",
                source_commit=commit,
                repo_root=root,
            )
            codex_again = package_factory.build(
                output_dir / "factory-codex-again.zip",
                target="codex",
                source_commit=commit,
                repo_root=root,
            )
            claude = package_factory.build(
                output_dir / "factory-claude.zip",
                target="claude-code",
                source_commit=commit,
                repo_root=root,
            )

            self.assertEqual(codex.output.read_bytes(), codex_again.output.read_bytes())
            self.assertEqual(codex.provenance.read_bytes(), codex_again.provenance.read_bytes())
            self.assertEqual(codex.source_commit, commit)
            self.assertEqual(claude.source_commit, commit)
            self.assertEqual(codex.target, "codex")
            self.assertEqual(claude.target, "claude-code")
            self.assertEqual(codex.version, package_factory.VERSION)
            with __import__("zipfile").ZipFile(codex.output) as archive:
                codex_names = set(archive.namelist())
                self.assertIn(package_factory.CODEX_PLUGIN, codex_names)
                self.assertNotIn(package_factory.CLAUDE_PLUGIN, codex_names)
                self.assertIn("formal/BusinessRules.lean", codex_names)
                self.assertIn("formal/ChangeRisk.lean", codex_names)
                self.assertIn("formal/lakefile.toml", codex_names)
                self.assertIn("plugins/factory/factory/business_rules.py", codex_names)
                self.assertIn("plugins/factory/factory/clarification.py", codex_names)
                self.assertIn("plugins/factory/factory/evidence_learning.py", codex_names)
                self.assertIn("plugins/factory/factory/risk.py", codex_names)
                self.assertIn("docs/business-rules.md", codex_names)
                self.assertIn("docs/change-risk.md", codex_names)
                self.assertIn("docs/clarification.md", codex_names)
                self.assertIn("docs/evidence-learning.md", codex_names)
                self.assertIn("docs/self-hosting.md", codex_names)
                self.assertIn("docs/self-host-migration.md", codex_names)
                self.assertNotIn("README-ja.md", codex_names)
                self.assertIn("formal/StageGate.lean", codex_names)
                self.assertIn("formal/FutureRoot.lean", codex_names)
                self.assertIn("formal/self_host_policy_vectors.json", codex_names)
                codex_readme = archive.read("README.md").decode("utf-8")
                self.assertIn("(docs/business-rules.md)", codex_readme)
                self.assertIn("(docs/change-risk.md)", codex_readme)
                self.assertIn("(docs/clarification.md)", codex_readme)
                self.assertIn("(docs/evidence-learning.md)", codex_readme)
                self.assertIn("(docs/self-hosting.md)", codex_readme)
                self.assertIn("(docs/self-host-migration.md)", codex_readme)
            with __import__("zipfile").ZipFile(claude.output) as archive:
                claude_names = set(archive.namelist())
                self.assertIn(package_factory.CLAUDE_PLUGIN, claude_names)
                self.assertIn(package_factory.CODEX_PLUGIN, claude_names)
                self.assertIn("formal/BusinessRules.lean", claude_names)
                self.assertIn("formal/ChangeRisk.lean", claude_names)
                self.assertIn("formal/lakefile.toml", claude_names)
                self.assertIn("plugins/factory/factory/business_rules.py", claude_names)
                self.assertIn("plugins/factory/factory/clarification.py", claude_names)
                self.assertIn("plugins/factory/factory/evidence_learning.py", claude_names)
                self.assertIn("plugins/factory/factory/risk.py", claude_names)
                self.assertIn("docs/business-rules.md", claude_names)
                self.assertIn("docs/change-risk.md", claude_names)
                self.assertIn("docs/clarification.md", claude_names)
                self.assertIn("docs/evidence-learning.md", claude_names)
                self.assertIn("docs/self-hosting.md", claude_names)
                self.assertIn("docs/self-host-migration.md", claude_names)
                self.assertNotIn("README-ja.md", claude_names)
                self.assertIn("formal/StageGate.lean", claude_names)
                self.assertIn("formal/FutureRoot.lean", claude_names)
                self.assertIn("formal/self_host_policy_vectors.json", claude_names)
                claude_readme = archive.read("README.md").decode("utf-8")
                self.assertIn("(docs/business-rules.md)", claude_readme)
                self.assertIn("(docs/change-risk.md)", claude_readme)
                self.assertIn("(docs/clarification.md)", claude_readme)
                self.assertIn("(docs/evidence-learning.md)", claude_readme)
                self.assertIn("(docs/self-hosting.md)", claude_readme)
                self.assertIn("(docs/self-host-migration.md)", claude_readme)
            self.assertEqual(
                {name for name in codex_names if name.startswith("plugins/factory/factory/")},
                {name for name in claude_names if name.startswith("plugins/factory/factory/")},
            )

    def test_opencode_has_deterministic_namespaced_skills_and_no_marketplace(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "repo"
            commit = create_fixture_repository(root)
            first, second = [
                package_factory.build(
                    Path(temporary) / f"{name}.zip", target="opencode", source_commit=commit, repo_root=root
                )
                for name in ("first", "second")
            ]
            self.assertEqual(first.output.read_bytes(), second.output.read_bytes())
            self.assertEqual(first.provenance.read_bytes(), second.provenance.read_bytes())
            self.assertEqual(package_factory._default_output("opencode").name,
                             f"factory-{package_factory.VERSION}-opencode.zip")
            metadata = json.loads(first.provenance.read_bytes())
            self.assertEqual(metadata["target"], "opencode")
            self.assertEqual(metadata["source_commit"], commit)
            self.assertEqual(metadata["zip_sha256"], hashlib.sha256(first.output.read_bytes()).hexdigest())
            with zipfile.ZipFile(first.output) as archive:
                paths = archive.namelist()
                self.assertEqual(paths, sorted(paths))
                self.assertIn(package_factory.CODEX_PLUGIN, paths)
                self.assertIn("plugins/factory/bin/factory", paths)
                for excluded in (package_factory.CODEX_MARKETPLACE, package_factory.CLAUDE_MARKETPLACE,
                                 package_factory.CLAUDE_PLUGIN):
                    self.assertNotIn(excluded, paths)
                self.assertEqual([member["path"] for member in metadata["members"]], paths)
                for member in metadata["members"]:
                    path = member["path"]
                    self.assertEqual(member["sha256"], hashlib.sha256(archive.read(path)).hexdigest())
                    self.assertEqual(member["mode"], f"{archive.getinfo(path).external_attr >> 16:o}")
                self.assertEqual(
                    {path for path in paths if path.endswith("/SKILL.md")},
                    {f"plugins/factory/skills/factory-{skill}/SKILL.md" for skill in package_factory.SKILLS},
                )
                for skill in package_factory.SKILLS:
                    body = archive.read(f"plugins/factory/skills/factory-{skill}/SKILL.md").decode()
                    self.assertIn(f"\nname: factory-{skill}\ndescription: Test skill.\n", body)
                    self.assertIn("../../bin/factory", body)
                    self.assertIn("OpenCode", body)
                    self.assertNotIn("CLAUDE_PLUGIN_ROOT", body)
                    self.assertTrue(body.endswith("Never skip a gate.\n"))

    def test_operator_copy_rejects_missing_changed_and_ambiguous_root_definitions(self):
        line = b'PLUGIN_ROOT = ROOT / "plugins" / "factory"\n'
        for bad in (b"", b"# " + line, line + line, line + b"PLUGIN_ROOT = bad\n"):
            with self.subTest(bad=bad), self.assertRaisesRegex(package_factory.PackageError, "PLUGIN_ROOT"):
                package_factory.installed_operator(bad)

    def test_opencode_rejects_unrecognized_root_instructions_and_ambiguous_names(self):
        header = b"---\nname: start\ndescription: Start.\n---\n"
        for data in (header + b"Do something else.", header.replace(b"name: start", b"name: start-extra")):
            with self.subTest(data=data), self.assertRaises(package_factory.PackageError):
                package_factory._opencode_skill("start", data)

    def test_rejects_dirty_operator_and_tracked_path_conflicting_with_generated_member(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "repo"
            commit = create_fixture_repository(root)
            output = Path(temporary) / "out.zip"
            doctor = root / "scripts/factory_doctor.py"
            original = doctor.read_bytes()
            doctor.write_bytes(original + b"# local change\n")
            with self.assertRaisesRegex(package_factory.PackageError, "differ from HEAD"):
                package_factory.build(output, source_commit=commit, repo_root=root)
            doctor.write_bytes(original)
            conflict = root / "plugins/factory/Scripts/factory_doctor.py"
            conflict.parent.mkdir()
            conflict.write_bytes(original)
            subprocess.run(["git", "-C", str(root), "add", str(conflict)], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "collision"], check=True)
            commit = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
            with self.assertRaisesRegex(package_factory.PackageError, "collision"):
                package_factory.build(output, target="opencode", source_commit=commit, repo_root=root)

    def test_packages_operators_and_declared_japanese_readme_for_all_targets(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "repo"
            root.mkdir()
            commit = create_fixture_repository(root, japanese_navigation=True)
            for target in package_factory.TARGETS:
                with self.subTest(target=target):
                    result = package_factory.build(
                        Path(temporary) / f"factory-{target}.zip",
                        target=target,
                        source_commit=commit,
                        repo_root=root,
                    )
                    self.assertIn("README-ja.md", result.files)
                    self.assertIn("docs/japanese-only.md", result.files)
                    with __import__("zipfile").ZipFile(result.output) as archive:
                        for path in ("scripts/factory_doctor.py", "scripts/factory_recipe_check.py"):
                            original = (root / path).read_bytes()
                            self.assertEqual(archive.read(path), original)
                            self.assertEqual(
                                archive.read(f"plugins/factory/{path}"),
                                original.replace(b'ROOT / "plugins" / "factory"', b"ROOT"),
                            )
                        if target in package_factory.MARKETPLACE_TARGETS:
                            for skill in package_factory.SKILLS:
                                name = f"plugins/factory/skills/{skill}/SKILL.md"
                                self.assertEqual(archive.read(name), (root / name).read_bytes())
                        self.assertIn("README-ja.md", archive.namelist())
                        self.assertIn("docs/japanese-only.md", archive.namelist())
                        self.assertIn('<a href="README-ja.md">', archive.read("README.md").decode("utf-8"))
                        self.assertIn('<a href="README.md">', archive.read("README-ja.md").decode("utf-8"))

    def test_rejects_declared_japanese_readme_or_guide_gaps(self):
        cases = (
            ({"include_japanese_readme": False}, "README-ja.md is missing"),
            ({"reverse_language_link": False}, "must include the English README language link"),
            ({"include_japanese_guide": False}, "Required package files are missing"),
        )
        with tempfile.TemporaryDirectory() as temporary:
            for index, (options, message) in enumerate(cases):
                with self.subTest(options=options):
                    root = Path(temporary) / f"repo-{index}"
                    root.mkdir()
                    commit = create_fixture_repository(root, japanese_navigation=True, **options)
                    with self.assertRaisesRegex(package_factory.PackageError, message):
                        package_factory.build(
                            Path(temporary) / f"factory-{index}.zip",
                            source_commit=commit,
                            repo_root=root,
                        )

    def test_rejects_uncommitted_japanese_readme_and_linked_guide_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "repo"
            root.mkdir()
            commit = create_fixture_repository(root, japanese_navigation=True)
            readme_ja = root / "README-ja.md"
            original_readme_ja = readme_ja.read_text(encoding="utf-8")
            readme_ja.write_text(original_readme_ja + "uncommitted\n", encoding="utf-8")
            with self.assertRaisesRegex(package_factory.PackageError, "differ from HEAD"):
                package_factory.build(
                    Path(temporary) / "readme-ja-dirty.zip",
                    source_commit=commit,
                    repo_root=root,
                )

            readme_ja.write_text(original_readme_ja, encoding="utf-8")
            guide = root / "docs/japanese-only.md"
            guide.write_text(guide.read_text(encoding="utf-8") + "uncommitted\n", encoding="utf-8")
            with self.assertRaisesRegex(package_factory.PackageError, "differ from HEAD"):
                package_factory.build(
                    Path(temporary) / "japanese-guide-dirty.zip",
                    source_commit=commit,
                    repo_root=root,
                )

    def test_rejects_worktree_only_package_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "repo"
            root.mkdir()
            commit = create_fixture_repository(root)
            (root / "plugins/factory/factory/cli.py").write_text("VALUE = 99\n", encoding="utf-8")
            with self.assertRaisesRegex(package_factory.PackageError, "differ from HEAD"):
                package_factory.build(
                    Path(temporary) / "factory.zip",
                    target="codex",
                    source_commit=commit,
                    repo_root=root,
                )

    def test_rejects_non_full_or_non_head_source_commit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "repo"
            root.mkdir()
            commit = create_fixture_repository(root)
            with self.assertRaisesRegex(package_factory.PackageError, "full 40- or 64-character"):
                package_factory.build(
                    Path(temporary) / "factory.zip", target="codex", source_commit="HEAD", repo_root=root
                )
            (root / "README.md").write_text("later commit\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "advance source"], check=True)
            with self.assertRaisesRegex(package_factory.PackageError, "must equal HEAD"):
                package_factory.build(
                    Path(temporary) / "factory.zip",
                    target="codex",
                    source_commit=commit,
                    repo_root=root,
                )

    def test_rejects_manifest_version_drift_and_unsafe_member_paths(self):
        with self.assertRaises(package_factory.PackageError):
            package_factory._check_paths(["plugins/factory/skills/Status/SKILL.md", "plugins/factory/skills/status/SKILL.md"])
        with self.assertRaises(package_factory.PackageError):
            package_factory._check_paths(["plugins/factory/skills/NUL.txt"])
        with self.assertRaises(package_factory.PackageError):
            package_factory._check_paths(["plugins/factory/../outside.py"])

        contents = {
            package_factory.CODEX_MARKETPLACE: json.dumps({
                "name": "dark-factory",
                "plugins": [{"name": "factory", "source": {"source": "local", "path": "./plugins/factory"}}],
            }).encode(),
            package_factory.CODEX_PLUGIN: json.dumps({
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "factory", "version": "0.11.0", "description": "old version",
            }).encode(),
            package_factory.CLAUDE_MARKETPLACE: json.dumps({
                "name": "dark-factory", "owner": {"name": "Test"},
                "plugins": [{"name": "factory", "source": "./plugins/factory", "version": package_factory.VERSION}],
            }).encode(),
            package_factory.CLAUDE_PLUGIN: json.dumps({
                "name": "factory", "version": package_factory.VERSION, "description": "test",
            }).encode(),
        }
        for skill in package_factory.SKILLS:
            contents[f"plugins/factory/skills/{skill}/SKILL.md"] = (
                f"---\nname: {skill}\ndescription: Test.\n---\n"
            ).encode()
        with self.assertRaisesRegex(package_factory.PackageError, "version is invalid"):
            package_factory._validate_manifests(contents)


if __name__ == "__main__":
    unittest.main()
