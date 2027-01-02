import json
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from factory import self_host, workflow


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
VECTOR_PATH = REPOSITORY_ROOT / "formal" / "self_host_policy_vectors.json"


class SelfHostPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vectors = json.loads(VECTOR_PATH.read_text(encoding="utf-8"))

    def test_shared_python_and_lean_classification_vectors(self):
        self.assertEqual(self.vectors["schema_version"], self_host.SELF_HOST_POLICY_VERSION)
        for vector in self.vectors["classifications"]:
            with self.subTest(path=vector["path"]):
                self.assertEqual(
                    self_host.classify_self_host_path(vector["path"]),
                    vector["class"],
                )
                self.assertIs(
                    self_host.hard_denied_path(vector["path"]),
                    vector["hard_denied"],
                )

    def test_grant_set_vectors_match_the_shared_fixture(self):
        for vector in self.vectors["grant_sets"]:
            with self.subTest(paths=vector["paths"]):
                self.assertIs(
                    self_host.self_host_scope_allowed(vector["paths"]),
                    vector["allowed"],
                )
                if vector["allowed"]:
                    self.assertEqual(self_host._paths(vector["paths"]), sorted(vector["paths"]))
                else:
                    with self.assertRaises(self_host.SelfHostError):
                        self_host._paths(vector["paths"])

    def test_execution_and_verification_paths_cannot_share_a_grant(self):
        for verification_path in (
            "tests/test_branch.py",
            "formal/SelfHostPolicy.lean",
            "formal/RecipeApproval.lean",
            "formal/ReviewVerdicts.lean",
        ):
            with self.subTest(verification_path=verification_path):
                with self.assertRaisesRegex(self_host.SelfHostError, "cannot share one grant"):
                    self_host._paths(
                        ["plugins/factory/factory/branch.py", verification_path]
                    )

    def test_hard_denies_precede_exact_allow_entries(self):
        denied = (
            "conftest.py",
            "tests/conftest.py",
            "sitecustomize.py",
            "usercustomize.py",
            ".circleci/config.yml",
            "ci/pipeline.yml",
            "Dockerfile",
            "formal/lakefile.toml",
            "Makefile",
            "formal/lean-toolchain",
            "formal/lakefile.toml",
            ".git/config",
            ".dark-factory/graphs/.gitignore",
            ".dark-factory/graphs/graph.json",
            "codekb/graphs/graph.json",
            "codekb/docs/architecture.md",
            "codekb/state/.gitignore",
            ".DARK-FACTORY/GRAPHS/GRAPH.JSON",
            ".dark-factory/graphs/" + "a" * 32 + ".json",
            ".DARK-FACTORY/GRAPHS/" + "A" * 32 + ".JSON",
            ".github/workflows/test.yml",
            ".vscode/tasks.json",
            ".devcontainer/devcontainer.json",
            ".husky/pre-commit",
            "plugins/factory/launcher/factory",
            "plugins/factory/factory/__init__.py",
            "plugins/factory/factory/__main__.py",
            "plugins/factory/factory/self_host.py",
            "plugins/factory/plugin.json",
        )
        for path in denied:
            with self.subTest(path=path):
                self.assertEqual(self_host.classify_self_host_path(path), "hard_deny")
                with self.assertRaises(self_host.SelfHostError):
                    self_host._validate_path(path)

    def test_operator_control_files_cannot_be_added_to_a_self_host_grant(self):
        denied = (
            ".claude/settings.json",
            "setup.py",
            "noxfile.py",
            "formal/lakefile.lean",
            ".gitlab-ci.yml",
        )
        self.assertEqual(self_host.classify_self_host_path(denied[0]), "hard_deny")
        for path in denied:
            with self.subTest(path=path), self.assertRaises(self_host.SelfHostError):
                self_host._paths([path])

    def test_self_host_receipt_requires_preview_and_verify_to_pass(self):
        for blocked_stage, blocked_status in (("preview", "failed"), ("verify", "blocked")):
            with self.subTest(stage=blocked_stage):
                expected_issue_digest = "b" * 64
                state = {
                    "revision": "a" * 40,
                    "self_host_scope": {"scope": "fixture"},
                    "issue": {"number": 1, "title": "Fixture", "body": "Local only"},
                    "stages": {
                        stage: {"status": "passed"}
                        for stage in workflow.STAGES
                    },
                }
                state["stages"][blocked_stage]["status"] = blocked_status
                factory = object.__new__(workflow.Factory)
                factory._self_host_grant = SimpleNamespace(
                    issue_sha256=expected_issue_digest
                )
                factory.store = SimpleNamespace(load=lambda _run_id: state)
                factory._scope_record = lambda: {"scope": "fixture"}
                factory._check_self_host = lambda _revision, _state: None
                factory._pinned_business_rule_bundle = lambda _state: (None, [])

                with patch(
                    "factory.workflow.self_host.issue_digest",
                    return_value=expected_issue_digest,
                ):
                    with self.assertRaisesRegex(
                        workflow.WorkflowError,
                        "Self-host receipt requires every stage through verify to pass",
                    ):
                        factory.self_host_receipt("1" * 32)

    def test_nfc_casefold_ignored_characters_and_short_names_protect_controls(self):
        denied = (
            ".GITHUB/workflows/test.yml",
            ".g\u200bithub/workflows/test.yml",
            ".GITHU~1/workflows/test.yml",
            ".GIT/config",
        )
        for path in denied:
            with self.subTest(path=path):
                self.assertTrue(self_host.hard_denied_path(path))
                with self.assertRaises(self_host.SelfHostError):
                    self_host._validate_path(path)

        self.assertEqual(self_host.classify_self_host_path("docs/日本語.md"), "unknown")
        with self.assertRaisesRegex(self_host.SelfHostError, "versioned self-host path policy"):
            self_host._validate_path("docs/日本語.md")

    def test_training_material_is_listed_but_cannot_be_granted(self):
        for path in ("docs/prototype-to-production/guide.html",
                     "docs/prototype-to-production/field-master-lab/candidate/logic.py"):
            with self.subTest(path=path):
                self.assertEqual(self_host.classify_self_host_path(path), "ungrantable")
                self.assertFalse(self_host.self_host_scope_allowed([path]))
                with self.assertRaisesRegex(self_host.SelfHostError, "versioned self-host path policy"):
                    self_host._validate_path(path)

    def test_operator_smoke_test_cannot_be_granted_alone_or_with_other_tests(self):
        path = "tests/test_operator_smoke.py"
        self.assertEqual(self_host.classify_self_host_path(path), "ungrantable")
        self.assertTrue(self_host.self_host_scope_allowed(["tests/test_operator_scripts.py"]))
        for paths in ([path], ["tests/test_operator_scripts.py", path]):
            with self.subTest(paths=paths):
                self.assertFalse(self_host.self_host_scope_allowed(paths))
                with self.assertRaisesRegex(self_host.SelfHostError, "versioned self-host path policy"):
                    self_host._paths(paths)

    def test_new_files_in_the_policy_surface_must_be_explicitly_classified(self):
        unknown = []
        for current, directories, files in os.walk(REPOSITORY_ROOT):
            directories[:] = [name for name in directories if name != ".git"]
            for name in files:
                path = Path(current) / name
                relative = path.relative_to(REPOSITORY_ROOT).as_posix()
                if relative == ".git" or relative.startswith(".git/"):
                    continue
                if self_host.classify_self_host_path(relative) == "unknown":
                    unknown.append(relative)
        self.assertEqual(unknown, [], f"unclassified self-host policy paths: {sorted(unknown)!r}")


if __name__ == "__main__":
    unittest.main()
