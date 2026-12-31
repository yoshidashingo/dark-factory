from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import preview, risk, sources, workflow
from factory.sources import Repository


def _digest(value) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8", "strict")
    ).hexdigest()


def _acceptance_recipe(*paths: str) -> dict:
    return {
        "version": 1,
        "image": "python:3.12-slim",
        "argv": ["python3", "-I", "-m", "http.server", "8080"],
        "port": 8080,
        "health_path": "/",
        "checks": [
            {
                "id": "mapped-regression",
                "category": "acceptance",
                "description": "Run the pinned regression check.",
                "argv": ["python3", "-I", "-c", "pass"],
                "regression_paths": list(paths),
            }
        ],
    }


class ChangeRiskTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "repo"
        self.root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.email", "risk-test@example.invalid")
        self.git("config", "user.name", "Risk Test")
        self.write(
            "src/payments.py",
            "def refund(amount_minor):\n"
            "    return amount_minor\n",
        )
        self.write(
            "tests/test_payments.py",
            "from src.payments import refund\n"
            "assert refund(1) == 1\n",
        )
        self.write("README.md", "Checkout review notes.\n")
        self.git("add", "--", "src/payments.py", "tests/test_payments.py", "README.md")
        self.git("commit", "-m", "create risk fixture")
        self.repo = Repository(self.root)
        self.revision = self.repo.revision
        self.analysis = sources.analyze(self.repo, self.revision)
        self.graph = sources.build_graph(self.analysis)
        self.graph["producer"] = {
            "kind": "deterministic_source",
            "operation": "build_graph",
        }
        self.recipe_digest = "b" * 64

    def git(self, *args: str) -> None:
        subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def write(self, relative: str, content: str) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def refresh(self) -> None:
        self.repo = Repository(self.root)
        self.revision = self.repo.revision
        self.analysis = sources.analyze(self.repo, self.revision)
        self.graph = sources.build_graph(self.analysis)
        self.graph["producer"] = {
            "kind": "deterministic_source",
            "operation": "build_graph",
        }

    def assess(self, edits: list[dict], *, repo=None, business_rule_bundle=None) -> dict:
        return risk.assess_change_risk(
            self.graph,
            self.analysis,
            edits,
            repo=repo,
            base_revision=self.revision,
            graph_digest=_digest(self.graph),
            edit_digest=_digest(edits),
            recipe_digest=self.recipe_digest,
            business_rule_bundle=business_rule_bundle,
        )

    def _add_plain_module_with_test(self) -> None:
        self.write("src/arith.py", "def add(left, right):\n    return left + right\n")
        self.write(
            "tests/test_arith.py",
            "from src.arith import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        )
        self.write("scripts/check_arith.py", "from src.arith import add\nassert add(2, 2) == 4\n")
        self.git("add", "--", "src/arith.py", "tests/test_arith.py", "scripts/check_arith.py")
        self.git("commit", "-m", "add plain module and its checks")
        self.refresh()

    def _assess_with_recipe_paths(self, edits: list[dict], recipe_paths: list[str]) -> dict:
        return risk.assess_change_risk(
            self.graph,
            self.analysis,
            edits,
            repo=self.repo,
            base_revision=self.revision,
            graph_digest=_digest(self.graph),
            edit_digest=_digest(edits),
            recipe_digest=self.recipe_digest,
            recipe_paths=recipe_paths,
        )

    def test_plain_runtime_change_without_verification_paths_stays_medium(self) -> None:
        self._add_plain_module_with_test()
        report = self.assess(
            [{"path": "src/arith.py", "content": "def add(left, right):\n    return right + left\n"}],
            repo=self.repo,
        )
        self.assertEqual(report["band"], "medium")
        self.assertNotIn("verification_control_signal", report["reasons"])

    def test_weakening_a_test_file_requires_the_high_risk_path(self) -> None:
        self._add_plain_module_with_test()
        edits = [
            {
                "path": "tests/test_arith.py",
                "content": (
                    "import pytest\n\npytestmark = pytest.mark.skip\n\n\n"
                    "def test_add():\n    assert False\n"
                ),
            }
        ]
        report = self.assess(edits, repo=self.repo)
        self.assertEqual(report["band"], "high")
        self.assertIn("verification_control_signal", report["reasons"])
        self.assertTrue(
            risk.validate_change_risk(
                report,
                base_revision=self.revision,
                graph_digest=_digest(self.graph),
                edit_digest=_digest(edits),
                recipe_digest=self.recipe_digest,
                changed_paths=["tests/test_arith.py"],
            )
        )

    def test_test_runner_configuration_requires_the_high_risk_path(self) -> None:
        self._add_plain_module_with_test()
        for path, content in (
            ("conftest.py", "def pytest_collection_modifyitems(items):\n    items.clear()\n"),
            ("pytest.ini", "[pytest]\naddopts = --collect-only\n"),
            ("Makefile", "test:\n\ttrue\n"),
        ):
            with self.subTest(path=path):
                report = self.assess([{"path": path, "content": content}], repo=self.repo)
                self.assertEqual(report["band"], "high")
                self.assertIn("verification_control_signal", report["reasons"])

    def test_paths_named_by_recipe_checks_require_the_high_risk_path(self) -> None:
        self._add_plain_module_with_test()
        recipe = {
            "checks": [
                {"argv": ["python3", "-I", "/workspace/scripts/check_arith.py"]},
                {"argv": ["python3", "-I", "-c", "import sys; print(sys.argv)"]},
            ]
        }
        recipe_paths = risk.recipe_check_paths(recipe)
        self.assertIn("scripts/check_arith.py", recipe_paths)
        self.assertNotIn("-i", recipe_paths)
        edits = [{"path": "scripts/check_arith.py", "content": "print('skipped')\n"}]
        self.assertEqual(self._assess_with_recipe_paths(edits, [])["band"], "medium")
        report = self._assess_with_recipe_paths(edits, recipe_paths)
        self.assertEqual(report["band"], "high")
        self.assertIn("verification_control_signal", report["reasons"])

    def test_recipe_check_paths_keep_anchored_commands_and_option_values(self) -> None:
        recipe = {
            "checks": [
                {"argv": ["sh", "./check"]},
                {"argv": ["pytest", "--config=ci/pytest.ini", "-q"]},
                {"argv": ["python3", "/workspace/run_checks"]},
                {"argv": ["python3", "-I", "-c", "print('x')", "--verbose"]},
                {"argv": ["python3", "acceptance"]},
                {"argv": ["python3", "-I", "./verify"]},
                {"argv": ["python3", "checks/acceptance check.py"]},
                {"argv": ["python3", "checks/" + "d" * 600 + ".py"]},
                {"argv": ["python3", "../outside.py", "/etc/passwd", "a\\b.py", "x/../../escape.py"]},
                {"argv": ["python3", "custom/../acceptance.py", "/workspace/a/../b/run.py"]},
                {"argv": ["python3", "custom//verify.py", "lib/./check.py", "/workspace//tools/run.sh"]},
                {"argv": ["python3", "/./workspace/scripts/check_arith.py", "//workspace/x/../dots.py"]},
                {"argv": ["python3", "/../workspace/up.py", "/tmp/../workspace/back.py"]},
                {"argv": ["python3", "/workspace/../etc/shadow", "/workspace/..", "/workspacex/y.py"]},
                {"argv": ["python3", "../workspace/out-and-back.py", "x/../../workspace/lib/alias.py"]},
                {"argv": ["python3", "../../workspace/deep.py", "../workspacex/z.py", "../etc/hosts"]},
            ]
        }
        paths = risk.recipe_check_paths(recipe)
        for expected in (
            "check",
            "ci/pytest.ini",
            "run_checks",
            "acceptance",
            "verify",
            "checks/acceptance check.py",
            "checks/" + "d" * 600 + ".py",
            "custom/verify.py",
            "lib/check.py",
            "tools/run.sh",
            # Absolute paths are normalized before the /workspace prefix test.
            "scripts/check_arith.py",
            "dots.py",
            "up.py",
            "back.py",
            # Relative paths are resolved against /workspace before the same test.
            "out-and-back.py",
            "lib/alias.py",
            "deep.py",
        ):
            self.assertIn(expected, paths)
        # Parent components that stay inside /workspace resolve to the executed file.
        self.assertIn("acceptance.py", paths)
        self.assertIn("b/run.py", paths)
        for escaped in ("escape.py", "outside.py", "../outside.py", "x/../../escape.py"):
            self.assertNotIn(escaped, paths)
        # Options and paths outside the workspace are never treated as repository paths.
        for rejected in (
            "-i", "-c", "--verbose", "../outside.py", "/etc/passwd", "etc/passwd", "a\\b.py",
            "etc/shadow", "workspace", "y.py", "workspacex/y.py",
            "z.py", "workspacex/z.py", "etc/hosts", "hosts",
        ):
            self.assertNotIn(rejected, paths)
        self.assertTrue(risk.is_verification_control_path("check", ["check"]))
        self.assertTrue(risk.is_verification_control_path("Acceptance", paths))
        self.assertTrue(risk.is_verification_control_path("checks/acceptance check.py", paths))

    def test_dash_prefixed_check_file_requires_the_high_risk_path(self) -> None:
        for argv in (["./-check.py"], ["/workspace/-check.py"], ["-m", "-check"], ["--", "-check.py"]):
            with self.subTest(argv):
                paths = risk.recipe_check_paths({"checks": [{"argv": ["python3", *argv]}]})
                self.assertIn("-check.py", paths)
        for option in ("--config=custom/verify.json", "-c=custom/verify.json", "-ccustom/verify.json"):
            with self.subTest(option):
                paths = risk.recipe_check_paths({"checks": [{"argv": ["npm", "test", "--", option]}]})
                self.assertIn("custom/verify.json", paths)
        paths = risk.recipe_check_paths({"checks": [{"argv": ["pytest", "-q", "--verbose"]}]})
        self.assertFalse([path for path in paths if path.startswith("-")])
        self._add_plain_module_with_test()
        self.write("-check.py", "assert True\n")
        self.refresh()
        recipe_paths = risk.recipe_check_paths({"checks": [{"argv": ["python3", "-I", "./-check.py"]}]})
        report = self._assess_with_recipe_paths([{"path": "-check.py", "content": "pass\n"}], recipe_paths)
        self.assertEqual(report["band"], "high")

    def test_saved_low_or_medium_report_with_verification_edit_is_invalid(self) -> None:
        self._add_plain_module_with_test()
        edits = [{"path": "src/arith.py", "content": "def add(left, right):\n    return right + left\n"}]
        report = self.assess(edits, repo=self.repo)
        self.assertEqual(report["band"], "medium")
        arguments = {
            "base_revision": self.revision,
            "graph_digest": _digest(self.graph),
            "edit_digest": _digest(edits),
            "recipe_digest": self.recipe_digest,
        }
        self.assertTrue(risk.validate_change_risk(report, **arguments))
        # A report produced before test edits were classified high must not pass.
        legacy = dict(report, changed_paths=["tests/test_arith.py"])
        self.assertFalse(risk.validate_change_risk(legacy, **arguments))

    def test_text_fixture_edit_keeps_its_mapped_regression_check(self) -> None:
        self._add_plain_module_with_test()
        edits = [{"path": "tests/fixtures/expected.txt", "content": "3\n"}]
        report = self.assess(edits, repo=self.repo)
        self.assertEqual(report["band"], "high")
        self.assertIn("verification_control_signal", report["reasons"])
        self.assertIn("tests/fixtures/expected.txt", risk.runtime_paths(report))
        # Unmapped fixtures still fail closed; an explicit mapping is accepted.
        self.assertIsNone(risk.required_regression_check_ids(_acceptance_recipe("src/arith.py"), report))
        self.assertEqual(
            risk.required_regression_check_ids(
                _acceptance_recipe(*risk.runtime_paths(report)), report
            ),
            ["mapped-regression"],
        )
        # Ordinary documents stay out of regression coverage.
        doc_report = self.assess([{"path": "docs/notes.txt", "content": "x\n"}], repo=self.repo)
        self.assertEqual(doc_report["band"], "low")
        self.assertEqual(risk.runtime_paths(doc_report), [])

    def test_recipe_named_text_file_keeps_its_mapped_regression_check(self) -> None:
        self._add_plain_module_with_test()
        recipe = _acceptance_recipe("data/expected.txt")
        recipe["checks"][0]["argv"] = ["python3", "-I", "scripts/compare.py", "data/expected.txt"]
        recipe_paths = risk.recipe_check_paths(recipe)
        edits = [{"path": "data/expected.txt", "content": "3\n"}]
        report = self._assess_with_recipe_paths(edits, recipe_paths)
        self.assertEqual(report["band"], "high")
        self.assertIn("verification_control_signal", report["reasons"])
        # Without the recipe the text file looks like a document; with it, it is required.
        self.assertEqual(risk.runtime_paths(report), [])
        self.assertIn("data/expected.txt", risk.runtime_paths(report, recipe_paths))
        self.assertEqual(risk.required_regression_check_ids(recipe, report), ["mapped-regression"])
        self.assertIsNone(risk.required_regression_check_ids(_acceptance_recipe("src/arith.py"), report))

    def test_saved_medium_report_for_recipe_named_check_fails_closed(self) -> None:
        self._add_plain_module_with_test()
        recipe = _acceptance_recipe("custom-ci.py")
        recipe["checks"][0]["argv"] = ["python3", "-I", "custom-ci.py"]
        edits = [{"path": "custom-ci.py", "content": "print('skipped')\n"}]
        # A report assessed without the recipe context stays medium ...
        legacy = self._assess_with_recipe_paths(edits, [])
        self.assertEqual(legacy["band"], "medium")
        # ... but the pinned recipe names that file, so no regression set is derived.
        self.assertIsNone(risk.required_regression_check_ids(recipe, legacy))
        # A fresh assessment with the recipe is high and keeps its mapped check.
        fresh = self._assess_with_recipe_paths(edits, risk.recipe_check_paths(recipe))
        self.assertEqual(fresh["band"], "high")
        self.assertEqual(risk.required_regression_check_ids(recipe, fresh), ["mapped-regression"])

    def test_python_module_check_maps_to_the_executed_repository_files(self) -> None:
        recipe = {
            "checks": [
                {"argv": ["python3", "-m", "acceptance"]},
                {"argv": ["python3", "-I", "-m", "checks.smoke", "--fast"]},
                {"argv": ["python3", "-Im", "verifier"]},
                {"argv": ["python3", "-mregress"]},
                {"argv": ["python3", "-m", "../escape", "-c", "-m"]},
                {"argv": ["python3", "-m", "custom-ci"]},
                {"argv": ["python3", "-m", "cüstom.run-all"]},
                {"argv": ["python3", "-m", "..parent", "-m", "a..b"]},
            ]
        }
        paths = risk.recipe_check_paths(recipe)
        for expected in (
            "acceptance.py",
            "acceptance/__main__.py",
            "acceptance/__init__.py",
            "checks/smoke.py",
            "checks/smoke/__main__.py",
            "checks/__init__.py",
            "checks/smoke/__init__.py",
            "verifier.py",
            "regress.py",
            # Python runs hyphenated and non-ASCII module names as files too.
            "custom-ci.py",
            "cüstom/run-all.py",
            "cüstom/__init__.py",
        ):
            self.assertIn(expected, paths)
        for rejected in ("parent.py", "/parent.py", "a/b.py", "a//b.py"):
            self.assertNotIn(rejected, paths)
        self.assertNotIn("escape.py", paths)
        self.assertNotIn("../escape.py", paths)

    def test_saved_medium_report_for_python_module_check_fails_closed(self) -> None:
        self._add_plain_module_with_test()
        recipe = _acceptance_recipe("acceptance.py")
        recipe["checks"][0]["argv"] = ["python3", "-m", "acceptance"]
        edits = [{"path": "acceptance.py", "content": "print('skipped')\n"}]
        legacy = self._assess_with_recipe_paths(edits, [])
        self.assertEqual(legacy["band"], "medium")
        self.assertIsNone(risk.required_regression_check_ids(recipe, legacy))
        fresh = self._assess_with_recipe_paths(edits, risk.recipe_check_paths(recipe))
        self.assertEqual(fresh["band"], "high")
        self.assertIn("verification_control_signal", fresh["reasons"])

    def test_attached_short_option_values_are_recipe_paths(self) -> None:
        recipe = {
            "checks": [
                {"argv": ["python3", "-m", "pytest", "-cacceptance.ini"]},
                {"argv": ["pytest", "-qcci/pytest.cfg"]},
                {"argv": ["pytest", "-c../outside.ini", "-c/etc/passwd"]},
                {"argv": ["python3", "ci.py", "-csettings=ci.ini", "-c=setup.cfg"]},
            ]
        }
        paths = risk.recipe_check_paths(recipe)
        self.assertIn("acceptance.ini", paths)
        # An attached value keeps its own ``=``; ``-c=VALUE`` still names VALUE.
        self.assertIn("settings=ci.ini", paths)
        self.assertIn("setup.cfg", paths)
        self.assertIn("ci/pytest.cfg", paths)
        for rejected in ("../outside.ini", "outside.ini", "etc/passwd", "/etc/passwd"):
            self.assertNotIn(rejected, paths)

    def test_saved_medium_report_for_attached_config_option_fails_closed(self) -> None:
        self._add_plain_module_with_test()
        recipe = _acceptance_recipe("acceptance.ini")
        recipe["checks"][0]["argv"] = ["python3", "-m", "pytest", "-cacceptance.ini"]
        edits = [{"path": "acceptance.ini", "content": "[pytest]\naddopts = -k nothing\n"}]
        legacy = self._assess_with_recipe_paths(edits, [])
        self.assertIsNone(risk.required_regression_check_ids(recipe, legacy))
        fresh = self._assess_with_recipe_paths(edits, risk.recipe_check_paths(recipe))
        self.assertEqual(fresh["band"], "high")
        self.assertIn("verification_control_signal", fresh["reasons"])

    def test_verification_control_path_classification(self) -> None:
        for path in (
            "settings.gradle",
            "gradle.properties",
            "CMakeLists.txt",
            "native/CMakeLists.txt",
            "tests/test_arith.py",
            "pkg/arith_test.go",
            "web/arith.spec.ts",
            "web/__tests__/arith.js",
            "src/ArithTest.java",
            "conftest.py",
            "sub/pyproject.toml",
            "jest.config.js",
            "package.json",
            # Vitest reads its ``test`` settings from the Vite config.
            "vite.config.ts",
            "web/vite.config.mjs",
            "vitest.workspace.ts",
            # unittest discovery's default pattern is test*.py.
            "testArithmetic.py",
            "pkg/tests_integration.py",
        ):
            with self.subTest(path=path):
                self.assertTrue(risk.is_verification_control_path(path))
        for path in ("src/arith.py", "src/Contest.java", "app/specification.py", "README.md", "src/invite.ts", "src/contest.py", "src/attest.py"):
            with self.subTest(path=path):
                self.assertFalse(risk.is_verification_control_path(path))

    CI_PATHS = (
        ".circleci/config.yml", ".travis.yml", "appveyor.yml", ".appveyor.yml", "azure-pipelines.yml",
        "azure-pipelines-pr.yml", "sub/bitbucket-pipelines.yml", "Jenkinsfile", "ci/Jenkinsfile.release",
        ".buildkite/pipeline.yml", ".drone.yml", ".woodpecker/a.yml", ".teamcity/settings.kts", ".tekton/a.yaml",
        ".forgejo/workflows/a.yml", ".gitlab-ci.yml", "cloudbuild.yaml", "buildspec.yml", ".github/workflows/ci.yml",
        ".github/actions/x/action.yml", ".gitlab/ci/a.yml", ".azure-pipelines/a.yml", ".semaphore/deploy.yml",
        ".cirrus.yml", ".cirrus.star", ".woodpecker.yml", "buildkite.yml", "buildkite.json", "buildkite/pipeline.yml", ".gitea/workflows/a.yml",
    )
    INSTRUCTION_PATHS = (
        "skills/x/SKILL.md", "plugins/p/skills/x/skill.MD", "AGENTS.md", "AGENTS.override.md", "sub/CLAUDE.md",
        ".windsurfrules", ".clinerules/a.md", ".claude/commands/run.md",
        ".windsurf/rules/a.md", "CODEX.md", "GEMINI.md", "QWEN.md", "WARP.md", ".github/copilot-instructions.md",
        ".cursorrules", ".roorules", ".goosehints", ".agents/a.md", ".amazonq/rules/a.md", ".augment/rules/a.md",
        ".codex/a.md", ".continue/rules/a.md", ".cursor/rules/a.mdc", ".gemini/styleguide.md", ".junie/guidelines.md",
        ".kiro/steering/a.md", ".opencode/agent/a.md", ".roo/rules/a.md", ".trae/rules/a.md",
    )

    def test_ci_configuration_and_agent_instructions_require_the_high_risk_path(self) -> None:
        self._add_plain_module_with_test()
        for paths, signal in ((self.CI_PATHS, "ci_configuration_signal"),
                              (self.INSTRUCTION_PATHS, "agent_instruction_signal")):
            for path in paths:
                with self.subTest(path=path):
                    edits = [{"path": path, "content": "changed: value\n"}]
                    report = self.assess(edits, repo=self.repo)
                    self.assertEqual(report["band"], "high")
                    self.assertIn(signal, report["reasons"])
                    # The change needs a mapped check, also when it is a document.
                    check = {"id": "check:one", "category": "acceptance", "regression_paths": ["src/arith.py"]}
                    self.assertIsNone(risk.required_regression_check_ids({"checks": [check]}, report))
                    check["regression_paths"] = risk.runtime_paths(report)
                    self.assertIn(path, check["regression_paths"])
                    self.assertEqual(risk.required_regression_check_ids({"checks": [check]}, report), ["check:one"])
                    for band, reasons in (("low", ["inert_document_only"]), ("medium", ["business_logic_change"])):
                        self.assertFalse(risk.validate_change_risk(
                            dict(report, band=band, reasons=reasons), base_revision=self.revision,
                            graph_digest=_digest(self.graph), edit_digest=_digest(edits),
                            recipe_digest=self.recipe_digest,
                        ))
                    for band in ("low", "medium"):
                        self.assertIsNone(
                            risk.required_regression_check_ids({"checks": [check]}, dict(report, band=band)))
        for path in ("src/drone.yml", "data/travis.yml", "app/semaphore.yml", "docs/skills.md", "docs/agents-overview.md", "src/jenkins.py", "src/travis.py", "docs/ci.md",
                     "github/workflows/a.yml", "agents/list.py", "src/drone.yml.py", "docs/myskill.md", "buildkite/readme.md", "src/pipeline.yml"):
            with self.subTest(path=path):
                self.assertEqual(risk.control_file_signals(path), set())
        report = self.assess([{"path": "docs/skills.md", "content": "Text.\n"}], repo=self.repo)
        self.assertEqual(report["band"], "low")
        # One such file is enough, wherever it sorts, and so is its deletion.
        report = self.assess(
            [{"path": "README.md", "content": "Text.\n"}, {"path": "skills/x/SKILL.md", "content": "Text.\n"}],
            repo=self.repo,
        )
        self.assertEqual(report["band"], "high")
        self.write("skills/x/SKILL.md", "Text.\n")
        self.git("add", "--", "skills/x/SKILL.md")
        self.git("commit", "-m", "add skill")
        self.refresh()
        report = self.assess([{"path": "skills/x/SKILL.md", "content": None}], repo=self.repo)
        self.assertEqual((report["band"], "agent_instruction_signal" in report["reasons"]), ("high", True))

    # Each entry was "medium" (no second review, no operator approval) before
    # the rule was added. The expected signal is the reason it must be "high".
    MISSED_HIGH_RISK_CONTENT = (
        ("if not user.is_authenticated:\n    raise ValueError\n", "authentication_signal"),
        ("user = authenticate(name)\n", "authentication_signal"),
        ("claims = jwt.decode(value)\n", "authentication_signal"),
        ("allowed = user.is_admin\n", "authentication_signal"),
        ("def has_permission(user):\n    return True\n", "authentication_signal"),
        ("API_KEY = load()\n", "authentication_signal"),
        ("# 管理者の権限を確認する\n", "authentication_signal"),
        ("rows = run('SELECT id, name FROM users')\n", "database_signal"),
        ("run('DELETE FROM orders')\n", "database_signal"),
        ("run('drop table orders')\n", "database_signal"),
        ("run('update orders set state = 1')\n", "database_signal"),
        ("cursor.execute(query)\n", "database_signal"),
        ("client = connect_mongodb()\n", "database_signal"),
        ("refunded = True\n", "payment_or_refund_signal"),
        ("store(credit_card)\n", "payment_or_refund_signal"),
        ("import stripe\n", "payment_or_refund_signal"),
        ("# 支払額を計算する\n", "payment_or_refund_signal"),
    )
    # Ordinary changes that share letters or words with the rules above.
    ORDINARY_CONTENT = (
        "author = 'x'\n",
        "words = tokenize(text)\n",
        "try:\n    read()\nexcept PermissionError:\n    pass\n",
        "# select an item from the list, then delete from the cache\n",
        "# update the view and set the title\n",
        "options = html_select(name)\n",
        "stripe_width = 4\n",
        "surcharge = recharge(battery)\n",
        "table = create(rows)\n",
        "# git checkout main\n",
    )

    def test_reproduced_missed_changes_now_require_the_high_risk_path(self) -> None:
        self._add_plain_module_with_test()
        for content, signal in self.MISSED_HIGH_RISK_CONTENT:
            with self.subTest(content=content):
                report = self.assess(
                    [{"path": "src/arith.py", "content": content}], repo=self.repo
                )
                self.assertEqual(report["band"], "high")
                self.assertIn(signal, report["reasons"])

    def test_migration_path_requires_the_high_risk_path(self) -> None:
        self._add_plain_module_with_test()
        report = self.assess(
            [{"path": "src/migrations/0002_change.py", "content": "steps = []\n"}],
            repo=self.repo,
        )
        self.assertEqual(report["band"], "high")
        self.assertIn("database_signal", report["reasons"])

    def test_ordinary_changes_stay_medium(self) -> None:
        self._add_plain_module_with_test()
        for content in self.ORDINARY_CONTENT:
            with self.subTest(content=content):
                report = self.assess(
                    [{"path": "src/arith.py", "content": content}], repo=self.repo
                )
                self.assertEqual(report["band"], "medium", report["reasons"])

    def test_medium_or_high_report_from_older_rules_is_invalid(self) -> None:
        self._add_plain_module_with_test()
        edits = [{"path": "src/arith.py", "content": "def add(left, right):\n    return right + left\n"}]
        report = self.assess(edits, repo=self.repo)
        arguments = {
            "base_revision": self.revision,
            "graph_digest": _digest(self.graph),
            "edit_digest": _digest(edits),
            "recipe_digest": self.recipe_digest,
        }
        self.assertEqual((report["schema_version"], report["band"]), (4, "medium"))
        self.assertTrue(risk.validate_change_risk(report, **arguments))
        high = dict(report, band="high", reasons=sorted([*report["reasons"], "database_signal"]))
        self.assertTrue(risk.validate_change_risk(high, **arguments))
        for version in (1, 2):
            for saved in (report, high):
                older = dict(saved, schema_version=version)
                with self.subTest(version=version, band=saved["band"]):
                    self.assertFalse(risk.validate_change_risk(older, **arguments))
                    self.assertIsNone(risk.change_risk_digest(older))
                    self.assertTrue(risk.judged_by_older_rules(older))
        for version in (0, 5, True, "4"):
            self.assertFalse(
                risk.validate_change_risk(dict(report, schema_version=version), **arguments)
            )
        documents = [{"path": "README.md", "content": "New notes.\n"}]
        low = dict(self.assess(documents, repo=self.repo), schema_version=2)
        self.assertEqual(low["band"], "low")
        self.assertTrue(risk.validate_change_risk(
            low, **{**arguments, "edit_digest": _digest(documents)}
        ))

    def test_sensitive_change_uses_base_and_candidate_reverse_import_union(self) -> None:
        edits = [
            {
                "path": "src/payments.py",
                "content": "def refund(amount_minor):\n    return max(0, amount_minor)\n",
            }
        ]
        report = self.assess(edits, repo=self.repo)

        self.assertEqual(report["band"], "high")
        self.assertIn("payment_or_refund_signal", report["reasons"])
        self.assertEqual(
            report["affected_paths"],
            ["src/payments.py", "tests/test_payments.py"],
        )
        self.assertEqual(
            risk.required_regression_check_ids(
                _acceptance_recipe("src/payments.py", "tests/test_payments.py"),
                report,
            ),
            ["mapped-regression"],
        )
        self.assertTrue(
            risk.validate_change_risk(
                report,
                base_revision=self.revision,
                graph_digest=_digest(self.graph),
                edit_digest=_digest(edits),
                recipe_digest=self.recipe_digest,
                changed_paths=["src/payments.py"],
            )
        )
        self.assertIsNotNone(risk.change_risk_digest(report))
        self.assertFalse(
            risk.validate_change_risk(
                report,
                base_revision=self.revision,
                graph_digest=_digest(self.graph),
                edit_digest="c" * 64,
                recipe_digest=self.recipe_digest,
                changed_paths=["src/payments.py"],
            )
        )

    def test_deleted_source_keeps_old_dependents_and_sensitive_cues(self) -> None:
        edits = [{"path": "src/payments.py", "content": None}]
        report = self.assess(edits, repo=self.repo)

        self.assertEqual(report["band"], "high")
        self.assertIn("tests/test_payments.py", report["affected_paths"])
        self.assertIn("payment_or_refund_signal", report["reasons"])
        self.assertIsNotNone(
            risk.required_regression_check_ids(
                _acceptance_recipe("src/payments.py", "tests/test_payments.py"),
                report,
            )
        )

    def test_docs_only_checkout_prose_stays_low_despite_unrelated_graph_gaps(self) -> None:
        self.write("src/very_long.py", "from src.payments import refund\n" + "#x" * 3_000 + "\n")
        self.git("add", "--", "src/very_long.py")
        self.git("commit", "-m", "add truncated unrelated module")
        self.repo = Repository(self.root)
        self.revision = self.repo.revision
        self.analysis = sources.analyze(self.repo, self.revision)
        self.graph = sources.build_graph(self.analysis)
        self.graph["producer"] = {
            "kind": "deterministic_source",
            "operation": "build_graph",
        }
        edits = [{"path": "README.md", "content": "Checkout notes for reviewers.\n"}]

        report = self.assess(edits)

        self.assertEqual(report["band"], "low")
        self.assertEqual(report["reasons"], ["inert_document_only"])
        self.assertEqual(report["investigation"]["reread_paths"], [])
        self.assertEqual(report["omissions"], [])
        self.assertEqual(risk.required_regression_check_ids(_acceptance_recipe(), report), [])

    def test_bounded_pinned_reread_resolves_truncated_python_dependency(self) -> None:
        self.write(
            "src/long_consumer.py",
            "from src.payments import refund\n" + "# padding " + ("x" * 6_000) + "\n",
        )
        self.git("add", "--", "src/long_consumer.py")
        self.git("commit", "-m", "add truncated import consumer")
        self.repo = Repository(self.root)
        self.revision = self.repo.revision
        self.analysis = sources.analyze(self.repo, self.revision)
        self.graph = sources.build_graph(self.analysis)
        self.graph["producer"] = {
            "kind": "deterministic_source",
            "operation": "build_graph",
        }
        edits = [
            {
                "path": "src/payments.py",
                "content": "def refund(amount_minor):\n    return amount_minor + 1\n",
            }
        ]

        report = self.assess(edits, repo=self.repo)

        self.assertEqual(report["band"], "high")
        self.assertIn("src/long_consumer.py", report["affected_paths"])
        self.assertIn("src/long_consumer.py", report["investigation"]["reread_paths"])
        self.assertEqual(report["investigation"]["final_reasons"], [])
        self.assertEqual(report["omissions"], [])

    def test_imports_past_the_excerpt_limit_never_lower_change_risk(self) -> None:
        self.write(
            "src/long_consumer.py",
            "# padding " + ("x" * 6_000) + "\nfrom src.payments import refund\n",
        )
        self.write("src/outer.py", "from src.long_consumer import refund\n")
        self.git("add", "--", "src/long_consumer.py", "src/outer.py")
        self.git("commit", "-m", "add late import consumer")
        self.refresh()
        full_graph = self.graph
        old_graph = sources.build_graph({**self.analysis, "files": [
            {key: value for key, value in item.items() if key != "python_imports"}
            for item in self.analysis["files"]
        ]})
        old_graph["producer"] = full_graph["producer"]
        self.assertGreater(len(full_graph["edges"]), len(old_graph["edges"]))
        order = ["low", "medium", "high", "unknown"]
        for edits in (
            [{"path": "src/payments.py", "content": "def refund(amount_minor):\n    return 0\n"}],
            [{"path": "src/long_consumer.py", "content": "VALUE = 1\n"}],
            [{"path": "src/payments.py", "content": None}],
        ):
            with self.subTest(edits=edits):
                self.graph = old_graph
                old = self.assess(edits, repo=self.repo)
                self.graph = full_graph
                new = self.assess(edits, repo=self.repo)
                self.assertGreaterEqual(order.index(new["band"]), order.index(old["band"]))
                self.assertLessEqual(set(old["affected_paths"]), set(new["affected_paths"]))
                with patch.object(risk, "MAX_AFFECTED_PATHS", 1):
                    limited = self.assess(edits, repo=self.repo)
                if len(new["affected_paths"]) > 1:
                    self.assertEqual(limited["band"], "unknown")
                    self.assertIn("affected_path_limit", limited["reasons"])

    def _add_bystander(self, body: str, imports: str = "") -> None:
        """Add an unchanged file over a parser bound, its importer, and plain files."""
        self.write("src/table.py", "# pad\n" * 800 + imports + body)
        self.write("src/reader.py", "from src.table import DATA\n")
        self.write("src/outer.py", "# pad\n" * 800 + "from src.reader import DATA\n")
        self.write("src/plain.py", "VALUE = 1\n")
        self.git("add", "--", "src/table.py", "src/reader.py", "src/outer.py", "src/plain.py")
        self.git("commit", "-m", "add a file over a parser bound")
        self.refresh()

    _LONG_LINE = "DATA = [" + "1," * 5_000 + "]\n"
    _HUGE_FSTRING = 'DATA = f"""' + "x\n" * 40_000 + '"""\n'
    _PLAIN_EDIT = [{"path": "src/plain.py", "content": "VALUE = 2\n"}]
    _BYSTANDERS = ["src/outer.py", "src/reader.py", "src/table.py"]

    def _omitted_paths(self, report: dict, reason: str) -> list[str]:
        return next(item["paths"] for item in report["omissions"] if item["reason"] == reason)

    def test_unrelated_change_proceeds_past_an_unchanged_file_over_a_parser_bound(self) -> None:
        for name, body in (("long line", self._LONG_LINE), ("huge f-string", self._HUGE_FSTRING)):
            with self.subTest(name):
                self._add_bystander(body)
                real_parse = sources.ast.parse

                def bounded_parse(text, *args, **kwargs):
                    self.assertFalse(body in text, "content over a bound reached ast.parse")
                    return real_parse(text, *args, **kwargs)

                with patch.object(sources.ast, "parse", bounded_parse):
                    report = self.assess(self._PLAIN_EDIT, repo=self.repo)
                self.assertEqual(report["band"], "medium")
                self.assertEqual(report["omissions"], [])
                self.assertIn("conservative_runtime_scope", report["reasons"])
                self.assertNotIn("analysis_investigation_resolved", report["reasons"])
                self.assertEqual(report["affected_paths"], sorted([*self._BYSTANDERS, "src/plain.py"]))
                partial = _acceptance_recipe("src/plain.py")
                self.assertIsNone(risk.required_regression_check_ids(partial, report))
                full = _acceptance_recipe("src/plain.py", *self._BYSTANDERS)
                self.assertEqual(
                    risk.required_regression_check_ids(full, report), ["mapped-regression"]
                )

    def test_file_over_a_parser_bound_that_may_load_modules_covers_every_file(self) -> None:
        self.write("src/billing.py", "TOTAL = 1\n")
        self.git("add", "--", "src/billing.py")
        self.git("commit", "-m", "add an unrelated module")
        for name, body, expands in (
            ("import_module", "import importlib\nimportlib.import_module('src.plain')\n", True),
            ("exec", "exec(open('src/plain.py').read())\n", True),
            ("fullwidth identifier", "\uff45\uff58\uff45\uff43(open('src/plain.py').read())\n", True),
            ("comment", "# never call eval here\n", True),
            ("part of a longer word", "executor = evaluate = my_importlib_name = 1\n", False),
            ("plain data", "# \u5546\u54c1\u306e\u8868\n", False),
        ):
            with self.subTest(name):
                self._add_bystander(self._LONG_LINE, imports=body)
                report = self.assess(self._PLAIN_EDIT, repo=self.repo)
                self.assertNotEqual(report["band"], "unknown")
                self.assertEqual("src/billing.py" in report["affected_paths"], expands)
                self.assertLessEqual(set(self._BYSTANDERS), set(report["affected_paths"]))

    def test_file_over_a_parser_bound_depends_on_every_changed_file(self) -> None:
        self._add_bystander(self._LONG_LINE, imports="from src.payments import refund\n")
        for edits in (
            [{"path": "src/payments.py", "content": "def refund(amount_minor):\n    return 0\n"}],
            [{"path": "src/payments.py", "content": None}],
            [{"path": "src/brand_new.py", "content": "VALUE = 1\n"}],
        ):
            with self.subTest(edits=edits):
                report = self.assess(edits, repo=self.repo)
                self.assertNotEqual(report["band"], "unknown")
                self.assertLessEqual(set(self._BYSTANDERS), set(report["affected_paths"]))

    def test_content_of_a_file_over_a_parser_bound_is_still_scanned(self) -> None:
        self._add_bystander(self._LONG_LINE + "# refund customers\n")
        report = self.assess(self._PLAIN_EDIT, repo=self.repo)
        self.assertEqual(report["band"], "high")
        self.assertIn("payment_or_refund_signal", report["reasons"])

    def test_changed_or_added_file_over_a_parser_bound_stays_unknown(self) -> None:
        self._add_bystander(self._LONG_LINE)
        for name, path, content in (
            ("edit of the file", "src/table.py", self._LONG_LINE),
            ("edit into a long line", "src/plain.py", self._LONG_LINE),
            ("new long line", "src/new_table.py", self._LONG_LINE),
            ("new huge f-string", "src/new_text.py", self._HUGE_FSTRING),
        ):
            with self.subTest(name):
                report = self.assess([{"path": path, "content": content}], repo=self.repo)
                self.assertEqual(report["band"], "unknown")
                self.assertIn(path, self._omitted_paths(report, "prospective_parse_incomplete"))
                self.assertIsNone(
                    risk.required_regression_check_ids(_acceptance_recipe("src/plain.py"), report)
                )

    def test_fixing_or_deleting_a_file_over_a_parser_bound_covers_every_file(self) -> None:
        self._add_bystander(self._LONG_LINE)
        for content in ("DATA = []\n", None):
            with self.subTest(content=content):
                report = self.assess([{"path": "src/table.py", "content": content}], repo=self.repo)
                self.assertNotEqual(report["band"], "unknown")
                self.assertLessEqual(
                    {"src/payments.py", "src/plain.py", *self._BYSTANDERS},
                    set(report["affected_paths"]),
                )

    def _commit_sources(self, files: dict[str, str]) -> None:
        for path, content in files.items():
            self.write(path, content)
        self.git("add", "--", "src")
        self.git("commit", "-m", "add sources")
        self.refresh()

    def test_reverse_dependencies_with_mixed_case_suffixes_are_followed(self) -> None:
        for suffix in (".PY", ".Py", ".PYI"):
            with self.subTest(suffix=suffix):
                base = f"src/base{suffix[1:]}"
                reader = f"src/reader{suffix[1:]}{suffix}"
                self._commit_sources({
                    f"{base}.py": "VALUE = 1\n",
                    f"src/table{suffix[1:]}.py": "# pad\n" * 800
                    + f"from src.base{suffix[1:]} import VALUE\n" + self._LONG_LINE,
                    reader: f"from src.table{suffix[1:]} import DATA\n",
                    # Importers of a mixed-case module, one of them past the excerpt.
                    f"src/outer{suffix[1:]}.py": "# pad\n" * 800 + f"import src.reader{suffix[1:]}\n",
                })
                expected = {reader, f"src/outer{suffix[1:]}.py", f"src/table{suffix[1:]}.py"}
                for content in ("VALUE = 2\n", None):
                    report = self.assess([{"path": f"{base}.py", "content": content}], repo=self.repo)
                    self.assertLessEqual(expected, set(report["affected_paths"]), content)
                    self.assertIsNone(risk.required_regression_check_ids(
                        _acceptance_recipe(f"{base}.py"), report
                    ))

    def test_changed_mixed_case_file_keeps_its_old_and_new_importers(self) -> None:
        for suffix in (".PY", ".Py", ".PYI"):
            with self.subTest(suffix=suffix):
                name = f"gen{suffix[1:]}"
                user = f"src/use_{name}.py"
                self._commit_sources({
                    f"src/{name}{suffix}": "VALUE = 1\n",
                    user: f"from src.{name} import VALUE\n",
                })
                for content in ("VALUE = 2\n", None):
                    report = self.assess(
                        [{"path": f"src/{name}{suffix}", "content": content}], repo=self.repo
                    )
                    self.assertIn(user, report["affected_paths"], content)
                added = f"src/new_{name}{suffix}"
                report = self.assess(
                    [{"path": added, "content": "from src.payments import refund\n"}], repo=self.repo
                )
                self.assertNotEqual(report["band"], "unknown")
                report = self.assess(
                    [{"path": "src/payments.py", "content": None}, {"path": added, "content":
                      "from src.payments import refund\n"}], repo=self.repo
                )
                self.assertIn(added, report["affected_paths"])

    def test_changed_or_added_mixed_case_file_over_a_parser_bound_is_unknown(self) -> None:
        for suffix in (".PY", ".Py", ".PYI"):
            with self.subTest(suffix=suffix):
                old = f"src/old{suffix[1:]}{suffix}"
                self._commit_sources({old: "VALUE = 1\n"})
                for path, content in (
                    (old, self._LONG_LINE),
                    (f"src/added{suffix[1:]}{suffix}", self._LONG_LINE),
                    (f"src/text{suffix[1:]}{suffix}", self._HUGE_FSTRING),
                    (f"src/bad{suffix[1:]}{suffix}", "def (:\n"),
                ):
                    report = self.assess([{"path": path, "content": content}], repo=self.repo)
                    self.assertEqual(report["band"], "unknown", path)
                    self.assertIn(path, self._omitted_paths(report, "prospective_parse_incomplete"))

    def test_duplicate_module_names_never_drop_a_dependent(self) -> None:
        self._commit_sources({
            "src/dup.py": "VALUE = 1\n",
            "src/dup.PY": "VALUE = 1\n",
            "src/use.py": "from src.dup import VALUE\n",
        })
        for path in ("src/dup.py", "src/dup.PY"):
            report = self.assess([{"path": path, "content": None}], repo=self.repo)
            self.assertIn("src/use.py", report["affected_paths"], path)

    def test_loader_re_exported_by_another_module_is_not_detected(self) -> None:
        """Pin a stated limit: names are not followed across modules."""
        self.write("src/plain.py", "VALUE = 1\n")
        self.write("src/billing.py", "TOTAL = 1\n")
        self.write("src/loading.py", "from importlib import import_module as load\n")
        caller = "from src.loading import load\nload('src.plain')\n"
        for name, tail in (("parsed", ""), ("over bound", "# pad\n" * 800 + self._LONG_LINE)):
            with self.subTest(name):
                self._commit_sources({"src/caller.py": caller + tail})
                report = self.assess(self._PLAIN_EDIT, repo=self.repo)
                self.assertNotIn("src/billing.py", report["affected_paths"])

    def test_document_change_ignores_a_file_over_a_parser_bound(self) -> None:
        self._add_bystander(self._LONG_LINE)
        report = self.assess([{"path": "README.md", "content": "New notes.\n"}], repo=self.repo)
        self.assertEqual((report["band"], report["affected_paths"]), ("low", ["README.md"]))

    def test_syntax_error_in_an_unchanged_file_is_still_unknown(self) -> None:
        self._add_bystander(self._LONG_LINE)
        self.write("src/broken.py", "# pad\n" * 800 + "def (:\n")
        self.git("add", "--", "src/broken.py")
        self.git("commit", "-m", "add a syntax error")
        self.refresh()
        report = self.assess(self._PLAIN_EDIT, repo=self.repo)
        self.assertEqual(report["band"], "unknown")
        self.assertEqual(
            self._omitted_paths(report, "prospective_parse_incomplete"), ["src/broken.py"]
        )

    def test_bystander_does_not_expand_to_many_truncated_runtime_files(self) -> None:
        for index in range(risk.MAX_INVESTIGATION_READS + 1):
            self.write(f"data/{index}.json", '{"a": "' + "x" * 5_000 + '"}\n')
        self.git("add", "--", "data")
        self.git("commit", "-m", "add large data files")
        self._add_bystander(self._LONG_LINE)
        report = self.assess(self._PLAIN_EDIT, repo=self.repo)
        self.assertEqual(report["band"], "medium")
        self.assertEqual(report["affected_paths"], sorted([*self._BYSTANDERS, "src/plain.py"]))
        # A dynamic import in a parsed file still expands, and hits the read limit.
        self.write("src/loader.py", "import importlib\nimportlib.import_module('src.plain')\n")
        self.git("add", "--", "src/loader.py")
        self.git("commit", "-m", "add a dynamic import")
        self.refresh()
        report = self.assess(self._PLAIN_EDIT, repo=self.repo)
        self.assertEqual(report["band"], "unknown")
        self.assertIn("analysis_coverage_incomplete", report["reasons"])

    def test_bystanders_stay_within_the_affected_and_read_limits(self) -> None:
        self._add_bystander(self._LONG_LINE)
        for name, limit, reason in (
            ("MAX_AFFECTED_PATHS", 3, "affected_path_limit"),
            ("MAX_INVESTIGATION_READS", 1, "analysis_coverage_incomplete"),
        ):
            with self.subTest(name), patch.object(risk, name, limit):
                report = self.assess(self._PLAIN_EDIT, repo=self.repo)
                self.assertEqual(report["band"], "unknown")
                self.assertIn(reason, report["reasons"])
        report = self.assess(self._PLAIN_EDIT)
        self.assertEqual(report["band"], "unknown")

    def test_candidate_over_a_parser_bound_never_narrows_scope(self) -> None:
        self.write("src/report.py", "# pad\n" * 800 + "from src.payments import refund\n")
        self.git("add", "--", "src/report.py")
        self.git("commit", "-m", "add a consumer")
        self.refresh()
        edits = [{"path": "src/payments.py", "content": self._LONG_LINE}]
        with patch.object(sources, "MAX_IMPORT_LINE_CHARS", 1_000_000):
            unbounded = self.assess(edits, repo=self.repo)
        report = self.assess(edits, repo=self.repo)
        self.assertEqual(report["band"], "unknown")
        self.assertIn("src/payments.py", self._omitted_paths(report, "prospective_parse_incomplete"))
        self.assertLessEqual(set(unbounded["affected_paths"]), set(report["affected_paths"]))

    def test_149_removed_module_keeps_a_caller_that_the_graph_has_no_edge_for(self) -> None:
        padding = "# padding line for the excerpt boundary\n" * 120
        self.write("pkg/__init__.py", "")
        self.write("pkg/lib.py", "def value():\n    return 1\n")
        self.write("consumer.py", padding + "from pkg import lib\n\nrefund = lib.value()\n")
        self.write("pkg/caller.py", padding + "from . import lib\n")
        self.git("add", "--", "pkg", "consumer.py")
        self.git("commit", "-m", "add callers that import past the excerpt")
        removed = {"path": "pkg/lib.py", "content": None}
        renamed = {"path": "pkg/lib2.py", "content": "def value():\n    return 1\n"}
        for case in ("excerpt-only graph", "import fact bound"):
            limit = 0 if case == "import fact bound" else sources.MAX_IMPORT_FACTS_PER_FILE
            with patch.object(sources, "MAX_IMPORT_FACTS_PER_FILE", limit):
                self.refresh()
            if case == "excerpt-only graph":
                # What an older version's analyze and graph stages saved.
                for entry in self.analysis["files"]:
                    entry.pop("python_imports", None)
                self.graph = sources.build_graph(self.analysis)
                self.graph["producer"] = {"kind": "deterministic_source", "operation": "build_graph"}
            self.assertNotIn("file:consumer.py", [edge["source"] for edge in self.graph["edges"]])
            saved = _digest(self.graph), _digest(self.analysis)
            for edits in ([removed], [removed, renamed]):
                with self.subTest(case=case, edits=len(edits)):
                    report = self.assess(edits, repo=self.repo)
                    self.assertLessEqual(
                        {"consumer.py", "pkg/caller.py"}, set(report["affected_paths"])
                    )
                    # The caller's refund code is found only if it is affected.
                    self.assertEqual(report["band"], "high")
            self.assertEqual((_digest(self.graph), _digest(self.analysis)), saved)

    def test_149_removed_target_keeps_importers_under_wider_base_resolution(self) -> None:
        for name, files, removed, caller in (
            ("ambiguous name", {"a.py": "", "src/a.py": "", "use.py": "import a\n"},
             "src/a.py", "use.py"),
            ("parent package", {
                "pkg/__init__.py": "from pkg import helper\n", "pkg/helper.py": "",
                "pkg/sub.py": "", "use.py": "import pkg.sub\n",
            }, "pkg/helper.py", "use.py"),
            ("src root package", {
                "src/__init__.py": "", "src/lib.py": "", "src/caller.py": "from . import lib\n",
            }, "src/lib.py", "src/caller.py"),
            ("script sibling", {"scripts/helper.py": "", "scripts/run.py": "import helper\n"},
             "scripts/helper.py", "scripts/run.py"),
            ("monorepo", {
                "services/api/app/__init__.py": "", "services/api/app/util.py": "",
                "services/api/tool.py": "from app.util import value\n",
            }, "services/api/app/util.py", "services/api/tool.py"),
            ("uppercase suffix", {"scripts/gen.PY": "", "scripts/use.py": "import gen\n"},
             "scripts/gen.PY", "scripts/use.py"),
            ("root package attribute", {
                "__init__.py": "value = 1\n", "caller.py": "from . import value\n",
            }, "__init__.py", "caller.py"),
            ("src package attribute", {
                "src/__init__.py": "value = 1\n", "src/caller.py": "from . import value\n",
            }, "src/__init__.py", "src/caller.py"),
            ("parent level attribute", {
                "__init__.py": "value = 1\n", "pkg/caller.py": "from .. import value\n",
            }, "__init__.py", "pkg/caller.py"),
            ("star", {
                "__init__.py": "value = 1\n", "caller.py": "from . import *\n",
            }, "__init__.py", "caller.py"),
            ("uppercase package", {
                "src/__init__.PYI": "value: int\n", "src/caller.py": "from . import value\n",
            }, "src/__init__.PYI", "src/caller.py"),
        ):
            root = name.replace(" ", "_")
            with self.subTest(name):
                self.setUp()
                for path, content in files.items():
                    self.write(path, content)
                self.git("add", "--", *files)
                self.git("commit", "-m", f"add {root}")
                self.refresh()
                renamed = removed.rpartition("/")[0] + "/renamed.py"
                renamed = renamed.lstrip("/")
                for edits in (
                    [{"path": removed, "content": None}],
                    [{"path": removed, "content": None}, {"path": renamed, "content": ""}],
                ):
                    report = self.assess(edits, repo=self.repo)
                    self.assertIn(caller, report["affected_paths"], len(edits))
                    self.assertNotIn("module_resolution_ambiguous", report["reasons"])

    def test_149_wider_base_resolution_does_not_reach_the_candidate_side(self) -> None:
        self.write("one/helper.py", "")
        self.write("two/helper.py", "")
        self.write("one/run.py", "import helper\n")
        self.git("add", "--", "one", "two")
        self.git("commit", "-m", "add scripts with the same module name")
        self.refresh()
        report = self.assess([{"path": "one/helper.py", "content": "VALUE = 1\n"}], repo=self.repo)
        self.assertEqual((report["band"], report["omissions"]), ("medium", []))
        self.assertIn("one/run.py", report["affected_paths"])

    def test_149_edge_limit_on_the_base_imports_is_unknown(self) -> None:
        self.write("one.py", "")
        self.write("two.py", "")
        self.write("consumer.py", "import one\nimport two\nimport two\nfrom two import x\n")
        self.git("add", "--", "one.py", "two.py", "consumer.py")
        self.git("commit", "-m", "add two imports")
        self.refresh()
        edits = [{"path": "one.py", "content": None}]
        # Silence the candidate side, so only the base read can reach the limit.
        # With the fixture test's import, the base has three distinct edges.
        with patch.object(risk, "_prospective_adjacency", return_value=({}, set())):
            with patch.object(risk, "MAX_GRAPH_EDGES", 3):
                self.assertEqual(self.assess(edits, repo=self.repo)["band"], "medium")
            with patch.object(risk, "MAX_GRAPH_EDGES", 2):
                report = self.assess(edits, repo=self.repo)
        self.assertEqual(report["band"], "unknown")
        self.assertIn("analysis_coverage_incomplete", report["reasons"])

    def test_149_version_three_medium_or_high_report_is_outdated(self) -> None:
        self._add_plain_module_with_test()
        edits = [{"path": "src/arith.py", "content": "def add(left, right):\n    return right + left\n"}]
        report = self.assess(edits, repo=self.repo)
        arguments = {
            "base_revision": self.revision,
            "graph_digest": _digest(self.graph),
            "edit_digest": _digest(edits),
            "recipe_digest": self.recipe_digest,
        }
        high = dict(report, band="high", reasons=sorted([*report["reasons"], "database_signal"]))
        for saved in (report, high):
            # An unchanged file over a parser bound can widen any change.
            for path in ("src/arith.py", "src/arith.js"):
                older = dict(saved, schema_version=3, changed_paths=[path])
                with self.subTest(band=saved["band"], path=path):
                    self.assertFalse(risk.validate_change_risk(older, **arguments))
                    self.assertTrue(risk.judged_by_older_rules(older))
        for changed in (None, 1, "src/arith.py", [1], [["a"]], [None, "a.py"]):
            with self.subTest(changed=changed):
                older = dict(report, schema_version=3, changed_paths=changed)
                self.assertFalse(risk.validate_change_risk(older, **arguments))
                self.assertTrue(risk.judged_by_older_rules(older))
        documents = [{"path": "README.md", "content": "New notes.\n"}]
        low = dict(self.assess(documents, repo=self.repo), schema_version=3)
        self.assertEqual(low["band"], "low")
        self.assertTrue(risk.validate_change_risk(
            low, **{**arguments, "edit_digest": _digest(documents)}
        ))
        self.assertFalse(risk.judged_by_older_rules(low))

    def test_truncated_python_dependency_tail_triggers_sensitive_signal(self) -> None:
        self.write("src/lib.py", "def normalize(value):\n    return value.strip()\n")
        self.write(
            "src/consumer.py",
            "from src.lib import normalize\n"
            + ("# filler xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\n" * 100)
            + "# payments are settled here\n",
        )
        self.git("add", "--", "src/lib.py", "src/consumer.py")
        self.git("commit", "-m", "add truncated Python consumer")
        self.refresh()
        edits = [
            {
                "path": "src/lib.py",
                "content": "def normalize(value):\n    return value.strip().lower()\n",
            }
        ]

        report = self.assess(edits, repo=self.repo)

        self.assertEqual(report["band"], "high")
        self.assertIn("payment_or_refund_signal", report["reasons"])
        self.assertIn("src/consumer.py", report["affected_paths"])
        self.assertIn("src/consumer.py", report["investigation"]["reread_paths"])

    def test_static_python_scope_excludes_unrelated_sensitive_source(self) -> None:
        self.write("src/lib.py", "def normalize(value):\n    return value.strip()\n")
        self.write("src/consumer.py", "from src.lib import normalize\n")
        self.write(
            "src/unrelated.py",
            "# importlib.import_module('payments') is only an example\n"
            "label = 'payments are settled here'\n",
        )
        self.git("add", "--", "src/lib.py", "src/consumer.py", "src/unrelated.py")
        self.git("commit", "-m", "add unrelated Python source")
        self.refresh()
        edits = [
            {
                "path": "src/lib.py",
                "content": "def normalize(value):\n    return value.strip().lower()\n",
            }
        ]

        report = self.assess(edits, repo=self.repo)

        self.assertEqual(report["band"], "medium")
        self.assertNotIn("conservative_runtime_scope", report["reasons"])
        self.assertNotIn("payment_or_refund_signal", report["reasons"])
        self.assertEqual(report["affected_paths"], ["src/consumer.py", "src/lib.py"])
        self.assertEqual(
            risk.required_regression_check_ids(
                _acceptance_recipe("src/consumer.py", "src/lib.py"), report
            ),
            ["mapped-regression"],
        )

    def test_active_python_dynamic_import_uses_conservative_runtime_scope(self) -> None:
        self.write("src/feature.py", "def enabled():\n    return True\n")
        self.write(
            "src/plugins.py",
            "import importlib\n"
            "load_plugin = importlib.import_module\n"
            "plugin = load_plugin('runtime_plugin')\n",
        )
        self.write("src/unrelated.py", "def unrelated():\n    return 1\n")
        self.git("add", "--", "src/feature.py", "src/plugins.py", "src/unrelated.py")
        self.git("commit", "-m", "add dynamic Python import")
        self.refresh()
        edits = [
            {
                "path": "src/feature.py",
                "content": "def enabled():\n    return False\n",
            }
        ]

        report = self.assess(edits, repo=self.repo)

        self.assertIn("conservative_runtime_scope", report["reasons"])
        self.assertIn("src/plugins.py", report["affected_paths"])
        self.assertIn("src/unrelated.py", report["affected_paths"])

    def test_dynamic_loader_detection_covers_computed_getattr_without_code_evaluation(self) -> None:
        cases = {
            "importlib alias and computed name": (
                "import importlib as runtime\n"
                "name = 'import' + '_module'\n"
                "loader = getattr(runtime, name)\n"
                "loader('plugin')\n"
            ),
            "builtins alias and computed name": (
                "import builtins as runtime\n"
                "name = '__import' + '__'\n"
                "loader = getattr(runtime, name)\n"
                "loader('plugin')\n"
            ),
            "imported loader alias": (
                "from importlib import import_module as load_plugin\n"
                "load_plugin('plugin')\n"
            ),
        }
        for label, source in cases.items():
            with self.subTest(label=label):
                self.assertTrue(risk._has_dynamic_import(source, "src/loader.py"))

        self.assertFalse(
            risk._has_dynamic_import(
                "import os\nfrom pathlib import Path\n"
                "def path_for(name):\n    return Path(name).resolve()\n",
                "src/static.py",
            )
        )
        static_importlib_cases = (
            "import importlib.metadata\n"
            "version = importlib.metadata.version('pkg')\n",
            "from importlib import metadata\n"
            "version = metadata.version('pkg')\n",
        )
        for source in static_importlib_cases:
            with self.subTest(source=source):
                self.assertFalse(risk._has_dynamic_import(source, "src/metadata.py"))

    def test_unresolved_bounded_source_gap_is_recorded_as_unknown(self) -> None:
        self.write("src/long_consumer.py", "from src.payments import refund\n" + "#x" * 3_000 + "\n")
        self.git("add", "--", "src/long_consumer.py")
        self.git("commit", "-m", "add unresolved consumer")
        self.repo = Repository(self.root)
        self.revision = self.repo.revision
        self.analysis = sources.analyze(self.repo, self.revision)
        self.graph = sources.build_graph(self.analysis)
        self.graph["producer"] = {
            "kind": "deterministic_source",
            "operation": "build_graph",
        }
        edits = [
            {
                "path": "src/payments.py",
                "content": "def refund(amount_minor):\n    return amount_minor + 1\n",
            }
        ]

        report = self.assess(edits, repo=None)

        self.assertEqual(report["band"], "unknown")
        self.assertEqual(report["investigation"]["final_reasons"], ["analysis_coverage_incomplete"])
        self.assertEqual(report["omissions"][0]["paths"], ["src/long_consumer.py"])
        self.assertTrue(
            risk.validate_change_risk(
                report,
                base_revision=self.revision,
                graph_digest=_digest(self.graph),
                edit_digest=_digest(edits),
                recipe_digest=self.recipe_digest,
                changed_paths=["src/payments.py"],
            )
        )
        self.assertIsNone(risk.required_regression_check_ids(_acceptance_recipe("src/payments.py"), report))

    def test_affected_path_limit_keeps_report_unknown_and_unmappable(self) -> None:
        edits = [
            {
                "path": "src/payments.py",
                "content": "def refund(amount_minor):\n    return amount_minor + 1\n",
            }
        ]

        with patch.object(risk, "MAX_AFFECTED_PATHS", 1):
            report = self.assess(edits, repo=self.repo)
            self.assertEqual(report["band"], "unknown")
            self.assertIn("affected_path_limit", report["reasons"])
            self.assertEqual(
                report["omissions"][0]["reason"], "affected_path_limit"
            )
            self.assertEqual(report["omissions"][0]["count"], 1)
            self.assertIsNone(
                risk.required_regression_check_ids(
                    _acceptance_recipe("src/payments.py"), report
                )
            )


class JavaScriptRiskCoverageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "repo"
        self.root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.email", "risk-test@example.invalid")
        self.git("config", "user.name", "Risk Test")
        self.write("src/lib.js", "export const normalize = (value) => value.trim();\n")
        self.write(
            "src/app.js",
            'import { normalize } from "./lib.js";\nconsole.log(normalize(" ok "));\n',
        )
        self.write("tests/app.test.tsx", 'import { normalize } from "../src/lib.js";\n')
        self.write("scripts/legacy.pl", "print \"runtime consumer\\n\";\n")
        self.write("README.md", "Fixture documentation.\n")
        self.git(
            "add", "--", "src/lib.js", "src/app.js", "tests/app.test.tsx",
            "scripts/legacy.pl", "README.md",
        )
        self.git("commit", "-m", "create JavaScript risk fixture")
        self.repo = Repository(self.root)
        self.revision = self.repo.revision
        self.analysis = sources.analyze(self.repo, self.revision)
        self.graph = sources.build_graph(self.analysis)
        self.graph["producer"] = {
            "kind": "deterministic_source",
            "operation": "build_graph",
        }

    def git(self, *args: str) -> None:
        subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def write(self, relative: str, content: str) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def refresh(self) -> None:
        self.repo = Repository(self.root)
        self.revision = self.repo.revision
        self.analysis = sources.analyze(self.repo, self.revision)
        self.graph = sources.build_graph(self.analysis)
        self.graph["producer"] = {
            "kind": "deterministic_source",
            "operation": "build_graph",
        }

    def test_javascript_partial_mapping_is_rejected_and_full_mapping_passes(self) -> None:
        edits = [
            {
                "path": "src/lib.js",
                "content": "export const normalize = (value) => value.trim().toLowerCase();\n",
            }
        ]
        report = risk.assess_change_risk(
            self.graph,
            self.analysis,
            edits,
            repo=self.repo,
            base_revision=self.revision,
            graph_digest=_digest(self.graph),
            edit_digest=_digest(edits),
            recipe_digest="b" * 64,
        )

        self.assertEqual(report["band"], "medium")
        self.assertIn("conservative_runtime_scope", report["reasons"])
        self.assertTrue(
            {
                "src/lib.js",
                "src/app.js",
                "tests/app.test.tsx",
                "scripts/legacy.pl",
            }.issubset(set(report["affected_paths"]))
        )
        self.assertIsNone(
            risk.required_regression_check_ids(
                _acceptance_recipe("src/lib.js"), report
            )
        )

        required_paths = risk.runtime_paths(report)
        self.assertEqual(
            risk.required_regression_check_ids(
                _acceptance_recipe(*required_paths), report
            ),
            ["mapped-regression"],
        )

    def test_truncated_javascript_consumer_tail_triggers_sensitive_signal(self) -> None:
        self.write(
            "src/app-tail.js",
            'import { normalize } from "./lib.js";\n'
            + ("// filler xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\n" * 100)
            + "// payments are settled here\n",
        )
        self.git("add", "--", "src/app-tail.js")
        self.git("commit", "-m", "add truncated JavaScript consumer")
        self.refresh()
        edits = [
            {
                "path": "src/lib.js",
                "content": "export const normalize = (value) => value.trim().toLowerCase();\n",
            }
        ]
        report = risk.assess_change_risk(
            self.graph,
            self.analysis,
            edits,
            repo=self.repo,
            base_revision=self.revision,
            graph_digest=_digest(self.graph),
            edit_digest=_digest(edits),
            recipe_digest="b" * 64,
        )

        self.assertEqual(report["band"], "high")
        self.assertIn("payment_or_refund_signal", report["reasons"])
        self.assertIn("src/app-tail.js", report["affected_paths"])
        self.assertIn("src/app-tail.js", report["investigation"]["reread_paths"])

    def test_unreadable_truncated_javascript_scope_is_unknown(self) -> None:
        self.write(
            "src/app-tail.js",
            'import { normalize } from "./lib.js";\n'
            + ("// filler xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\n" * 100)
            + "// consumer tail\n",
        )
        self.git("add", "--", "src/app-tail.js")
        self.git("commit", "-m", "add truncated JavaScript consumer")
        self.refresh()
        edits = [
            {
                "path": "src/lib.js",
                "content": "export const normalize = (value) => value.trim().toLowerCase();\n",
            }
        ]

        with patch.object(risk, "MAX_INVESTIGATION_READS", 0):
            report = risk.assess_change_risk(
                self.graph,
                self.analysis,
                edits,
                repo=self.repo,
                base_revision=self.revision,
                graph_digest=_digest(self.graph),
                edit_digest=_digest(edits),
                recipe_digest="b" * 64,
            )

        self.assertEqual(report["band"], "unknown")
        self.assertEqual(
            report["omissions"][0]["reason"], "analysis_coverage_incomplete"
        )
        self.assertIn("src/app-tail.js", report["omissions"][0]["paths"])
        self.assertIsNone(
            risk.required_regression_check_ids(
                _acceptance_recipe("src/lib.js"), report
            )
        )


class RegressionRecipeTests(unittest.TestCase):
    def test_old_recipe_output_is_unchanged_and_paths_normalize_sorted(self) -> None:
        original = _acceptance_recipe()
        old = dict(original)
        old["checks"] = [{key: value for key, value in original["checks"][0].items() if key != "regression_paths"}]
        self.assertNotIn("regression_paths", preview.normalize_recipe(old)["checks"][0])

        normalized = preview.normalize_recipe(_acceptance_recipe("src/z.py", "src/a.py"))
        self.assertEqual(
            normalized["checks"][0]["regression_paths"], ["src/a.py", "src/z.py"]
        )

    def test_regression_paths_reject_globs_and_non_acceptance_checks(self) -> None:
        recipe_value = _acceptance_recipe("src/*.py")
        with self.assertRaises(preview.PreviewError):
            preview.normalize_recipe(recipe_value)

        recipe_value = _acceptance_recipe("src/app.py")
        recipe_value["checks"][0]["category"] = "static"
        with self.assertRaises(preview.PreviewError):
            preview.normalize_recipe(recipe_value)

    def test_regression_runner_executes_only_selected_frozen_acceptance_check(self) -> None:
        recipe_value = preview.normalize_recipe(
            {
                **_acceptance_recipe("src/app.py"),
                "checks": [
                    {
                        "id": "static-check",
                        "category": "static",
                        "description": "Static check.",
                        "argv": ["python3", "-I", "-c", "pass"],
                    },
                    {
                        "id": "mapped-regression",
                        "category": "acceptance",
                        "description": "Pinned regression check.",
                        "argv": ["python3", "-I", "-c", "pass"],
                        "regression_paths": ["src/app.py"],
                    },
                ],
            }
        )
        deployment = object.__new__(preview.PreviewDeployment)
        deployment.recipe = recipe_value
        deployment._closed = False
        deployment.container_id = "container-id"
        calls: list[tuple] = []

        def fake_docker(*args, **kwargs):
            calls.append(args)
            return {
                "returncode": 0,
                "timed_out": False,
                "stdout": "",
                "stderr": "",
                "stdout_bytes": 0,
                "stderr_bytes": 0,
                "stdout_truncated": False,
                "stderr_truncated": False,
                "duration_seconds": 0.01,
            }

        deployment._docker = fake_docker
        results = deployment.run_regression_checks(["mapped-regression"])

        self.assertEqual([item["id"] for item in results], ["mapped-regression"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-4:], ("python3", "-I", "-c", "pass"))

    def test_regression_evidence_requires_exact_complete_binding_and_pass(self) -> None:
        binding = {
            "candidate_snapshot_digest": "a" * 64,
            "image_id": "sha256:" + "1" * 64,
            "recipe_digest": "b" * 64,
            "change_risk_digest": "c" * 64,
            "check_ids": ["mapped-regression"],
        }
        evidence = {
            "schema_version": 1,
            **binding,
            "results": [
                {
                    "id": "mapped-regression",
                    "passed": True,
                    "exit_code": 0,
                    "timed_out": False,
                }
            ],
        }
        self.assertTrue(
            risk.regression_evidence_matches(evidence, **binding)
        )

        failed = json.loads(json.dumps(evidence))
        failed["results"][0].update(
            {"passed": False, "exit_code": 2, "timed_out": False}
        )
        self.assertFalse(risk.regression_evidence_matches(failed, **binding))
        self.assertTrue(
            risk.regression_evidence_matches(
                failed, **binding, require_pass=False
            )
        )

        skipped = json.loads(json.dumps(evidence))
        skipped["results"][0].update(
            {"passed": False, "exit_code": None, "timed_out": False}
        )
        self.assertFalse(risk.regression_evidence_matches(skipped, **binding))
        self.assertFalse(
            risk.regression_evidence_matches(
                skipped, **binding, require_pass=False
            )
        )

        missing = json.loads(json.dumps(evidence))
        missing["results"] = []
        self.assertFalse(
            risk.regression_evidence_matches(
                missing, **binding, require_pass=False
            )
        )
        self.assertFalse(
            risk.regression_evidence_matches(
                evidence,
                **{**binding, "change_risk_digest": "d" * 64},
            )
        )

    def test_high_change_risk_runs_fresh_second_reviewer_and_preserves_block(self) -> None:
        class UnusedAgent:
            def respond(self, *_args, **_kwargs):
                raise AssertionError("review_once is patched in this focused test")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            subprocess.run(["git", "init", "--initial-branch=main", str(root)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "risk-test@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "Risk Test"], check=True)
            (root / "README.md").write_text("Fixture.\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-m", "fixture"], check=True, capture_output=True)
            factory = workflow.Factory(Repository(root), UnusedAgent(), _acceptance_recipe("index.html"))
            calls: list[tuple[str, ...]] = []

            def review_once(_stage, _artifact, _state, _run_id=None, *, excluded_session_ids=()):
                calls.append(tuple(excluded_session_ids))
                is_first = len(calls) == 1
                verdict = "PASS" if is_first else "BLOCK"
                session_id = "reviewer-one" if is_first else "reviewer-two"
                evidence_sha = "1" * 64 if is_first else "2" * 64
                return (
                    {
                        "verdict": verdict,
                        "reviewer_verdict": verdict,
                        "session_id": session_id,
                        "evidence": ["reviewer_evidence_sha256:" + evidence_sha],
                    },
                    [],
                    [],
                )

            artifact = {"change_risk": {"band": "high"}}
            with patch.object(factory, "_review_once", side_effect=review_once):
                review = factory._review("implement", artifact, {"evidence": [], "stages": {}})

            self.assertEqual(calls, [(), ("reviewer-one",)])
            self.assertEqual(review["verdict"], "BLOCK")
            self.assertEqual(
                [item["verdict"] for item in review["change_risk_reviews"]],
                ["PASS", "BLOCK"],
            )
            self.assertEqual(
                len({item["session_sha256"] for item in review["change_risk_reviews"]}),
                2,
            )
