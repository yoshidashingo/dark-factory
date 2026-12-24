from __future__ import annotations

import importlib.util
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "factory_verify.py"


def load_contract():
    spec = importlib.util.spec_from_file_location("factory_verify_for_tests", SCRIPT)
    if spec is None or spec.loader is None:
        raise AssertionError("could not load the local verification contract")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LocalVerificationContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contract = load_contract()

    @staticmethod
    def fake_runner(calls):
        def run(command, *, environment, cwd=None):
            calls.append((list(command), dict(environment)))
            if command[-1:] == ["--version"]:
                output = "Python 3.14.1\n"
            elif "tests.test_preview.DockerPreviewIntegrationTests" in command:
                output = "Ran 6 tests in 0.12s\nOK\n"
            elif "-c" in command:
                output = "static_sources=12\n"
            else:
                output = "test_case (suite.case) ... skipped 'optional fixture check'\nRan 17 tests in 0.12s\nOK (skipped=1)\n"
            return subprocess.CompletedProcess(command, 0, output, "")

        return run

    def test_matrix_skip_and_required_rules_are_explicit(self):
        with patch.object(self.contract.shutil, "which", return_value=None):
            optional = self.contract.run_contract(
                which=lambda _name: None,
                environment={"PATH": ""},
            )
            required = self.contract.run_contract(
                require_matrix=True,
                require_lean=True,
                which=lambda _name: None,
                environment={"PATH": ""},
            )

        self.assertEqual(optional["summary"], {"passed": 0, "failed": 0, "skipped": 10})
        self.assertEqual(required["summary"]["failed"], 9)
        self.assertTrue(all(
            item["status"] == "SKIPPED"
            for item in optional["checks"]
        ))
        self.assertTrue(all(
            item["status"] == "FAIL"
            for item in required["checks"]
            if item["name"].startswith("python3.") or item["name"] == "lean:formal"
        ))
        docker = next(item for item in optional["checks"] if item["name"].startswith("docker:"))
        self.assertEqual(docker["status"], "SKIPPED")
        self.assertIn("does not contact a container daemon", docker["reason"])

    def test_static_acceptance_matrix_commands_and_skip_reasons(self):
        calls = []
        with patch.object(self.contract.shutil, "which", return_value=None):
            report = self.contract.run_contract(
                which=lambda name: "/fake/python3.14" if name == "python3.14" else None,
                runner=self.fake_runner(calls),
                environment={"PATH": ""},
            )

        python_checks = [item for item in report["checks"] if item["name"].startswith("python3.14:")]
        self.assertEqual([item["status"] for item in python_checks], ["PASS", "PASS"])
        acceptance = next(item for item in python_checks if item["name"].endswith(":acceptance"))
        self.assertEqual(acceptance["test_count"], 17)
        self.assertEqual(acceptance["skipped_test_reasons"], ["optional fixture check"])
        self.assertEqual(len(calls), 3)
        static_command = calls[1][0]
        acceptance_command = calls[2][0]
        self.assertIn("-c", static_command)
        self.assertIn("-m", acceptance_command)
        self.assertIn("unittest", acceptance_command)
        self.assertIn("-W", acceptance_command)
        self.assertEqual(calls[2][1]["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(
            calls[2][1]["PYTHONPATH"],
            os.pathsep.join((str(ROOT / "plugins" / "factory"), str(ROOT / "tests"))),
        )

    def test_docker_tests_run_only_after_explicit_opt_in(self):
        calls = []
        with patch.object(self.contract.shutil, "which", return_value=None):
            report = self.contract.run_contract(
                docker=True,
                which=lambda name: "/fake/python3.14" if name == "python3.14" else None,
                runner=self.fake_runner(calls),
                environment={"PATH": ""},
            )
        docker = next(item for item in report["checks"] if item["name"].startswith("docker:"))
        self.assertEqual(docker["status"], "PASS")
        command, environment = calls[-1]
        self.assertTrue(any("DockerPreviewIntegrationTests" in item for item in command))
        self.assertTrue(any("DockerFactoryEndToEndTests" in item for item in command))
        self.assertIn("tests.test_preview.DockerPreviewOwnerLabelIntegrationTests", command)
        self.assertIn("tests.test_business_rules.BusinessRuleTests.test_docker_e2e_accepts_correct_comparator_and_rejects_changed_comparator", command)
        self.assertIn("tests.test_business_workflow.BusinessWorkflowTests.test_docker_pipeline_verifies_live_binding_and_includes_it_in_report_and_receipt", command)
        self.assertEqual(environment["FACTORY_TEST_DOCKER"], "1")

    def test_exported_opt_in_variables_do_not_reach_the_ordinary_checks(self):
        calls = []
        exported = {"FACTORY_TEST_DOCKER": "1", "FACTORY_TEST_SOAK_SECONDS": "240"}
        with patch.dict(os.environ, exported), patch.object(self.contract.shutil, "which", return_value=None):
            self.contract.run_contract(
                which=lambda name: "/fake/python3.14" if name == "python3.14" else None,
                runner=self.fake_runner(calls),
                environment={"PATH": ""},
            )
        tests = [environment for command, environment in calls if "unittest" in command]
        self.assertTrue(tests)
        for environment in tests:
            self.assertFalse(set(exported) & set(environment))

    def test_required_checks_cannot_pass_with_skips_or_missing_tests(self):
        for name in ("lean:formal", "docker:local-integration"):
            for output in ("Ran 6 tests in 1.0s\nOK (skipped=1)", "Ran 0 tests in 1.0s\nOK"):
                with self.subTest(name=name, output=output):
                    result = self.contract._check_command(
                        name, ["test"], environment={},
                        runner=lambda command, **kwargs: subprocess.CompletedProcess(command, 0, output, ""),
                    )
                    self.assertEqual(result["status"], "FAIL")
        result = self.contract._check_command(
            "docker:local-integration", ["test"], environment={},
            runner=lambda command, **kwargs: subprocess.CompletedProcess(command, 0, "Ran 3 tests in 1.0s\nOK", ""),
        )
        self.assertEqual(result["status"], "FAIL")

    def test_python_version_mismatch_fails_instead_of_being_skipped(self):
        calls = []

        def mismatched_runner(command, *, environment, cwd=None):
            calls.append(list(command))
            return subprocess.CompletedProcess(command, 0, "Python 3.13.9\n", "")

        with patch.object(self.contract.shutil, "which", return_value=None):
            report = self.contract.run_contract(
                which=lambda name: "/fake/python3.14" if name == "python3.14" else None,
                runner=mismatched_runner,
                environment={"PATH": ""},
            )
        python_checks = [item for item in report["checks"] if item["name"].startswith("python3.14:")]
        self.assertEqual([item["status"] for item in python_checks], ["FAIL", "FAIL"])
        self.assertIn("did not report Python 3.14", python_checks[0]["reason"])
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
