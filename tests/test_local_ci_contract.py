from __future__ import annotations

import importlib.util
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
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

        self.assertEqual(optional["summary"], {"passed": 0, "failed": 0, "skipped": 6})
        self.assertEqual(required["summary"]["failed"], 5)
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

    def test_hosted_workflow_stays_safe_for_fork_pull_requests(self):
        workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        code = "\n".join(line for line in workflow.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotIn("pull_request_target", code)
        self.assertNotIn("secrets", code)
        # One block, at the top level, so that no job can override it.
        self.assertEqual(len(re.findall(r"(?m)^\s*permissions\s*:", code)), 1)
        block = re.search(r"(?m)^permissions:\n((?:[ \t]+.*\n|\n)+)", code)
        self.assertIsNotNone(block)
        self.assertEqual(block.group(1).split(), ["contents:", "read"])
        actions = [line for line in code.splitlines() if "uses:" in line]
        self.assertTrue(actions)
        for line in actions:
            self.assertRegex(line, r"uses: [\w./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+$")
        steps = re.split(r"(?m)^(?=      - )", code)
        checkouts = [step for step in steps if "actions/checkout@" in step]
        self.assertEqual(len(checkouts), sum("actions/checkout@" in line for line in actions))
        for step in checkouts:
            self.assertRegex(step, r"(?m)^        with:\n(?:          .*\n)*?          persist-credentials: false$")
        self.assertEqual(code.count("timeout-minutes:"), code.count("runs-on:"))
        self.assertIn("factory_verify.py --require-matrix", code)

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

    def parallel(self, files, **options):
        with tempfile.TemporaryDirectory() as directory:
            for name, source in files.items():
                (Path(directory) / name).write_text("import unittest\n" + source, encoding="utf-8")
            options.setdefault("jobs", 2)
            return self.contract._parallel_acceptance(
                "python3:acceptance", sys.executable, tests=Path(directory),
                environment=dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=directory), **options,
            )

    def assert_exited(self, pid):
        # A killed process may stay a zombie until its new parent reaps it.
        deadline = time.monotonic() + 30
        while True:
            state = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
            ).stdout.strip()
            if not state or state.startswith("Z") or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        self.assertTrue(not state or state.startswith("Z"), state)

    PASSING = "class T(unittest.TestCase):\n    def test_a(self): pass\n    def test_b(self): pass\n"

    def test_parallel_merges_counts_and_skips_including_fixture_skips(self):
        result = self.parallel({
            "test_a.py": self.PASSING,
            "test_b.py": (
                "class S(unittest.TestCase):\n    @unittest.skip('one')\n    def test_a(self): pass\n"
                "class F(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls): raise unittest.SkipTest('two')\n"
                "    def test_a(self): pass\n    def test_b(self): pass\n"
            ),
            "test_helpers_only.py": "",
        })
        self.assertEqual(result["status"], "PASS", result)
        self.assertEqual(result["name"], "python3:acceptance")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["test_count"], 3)
        self.assertEqual(result["skipped_test_reasons"], ["two", "one"])
        self.assertEqual(result["skipped_test_count"], 2)

    def test_parallel_fails_on_each_kind_of_module_failure(self):
        cases = {
            "failure": ("class T(unittest.TestCase):\n    def test_x(self): self.fail('boom')\n", {}),
            "import error": ("import no_such_module_here\n", {}),
            "crash": ("import os\nclass T(unittest.TestCase):\n    def test_x(self): os._exit(0)\n", {}),
            "timeout": ("import time\nclass T(unittest.TestCase):\n    def test_x(self): time.sleep(60)\n", {"timeout": 2}),
        }
        for label, (source, options) in cases.items():
            with self.subTest(label):
                result = self.parallel({"test_a.py": self.PASSING, "test_bad.py": source}, **options)
                self.assertEqual(result["status"], "FAIL", result)
                self.assertNotEqual(result["exit_code"], 0)
                self.assertIn("test_bad.py", result["reason"])
                self.assertIn("test_bad.py", result["diagnostic"])

    def test_parallel_fails_when_the_executed_total_differs_from_discovery(self):
        # Discovery counts two tests; the file's own run is made to hold only one.
        source = (
            "import sys\nclass T(unittest.TestCase):\n    def test_a(self): pass\n"
            "if '-c' in sys.argv:\n    T.test_b = T.test_a\n"
        )
        result = self.parallel({"test_a.py": source})
        self.assertEqual(result["status"], "FAIL", result)
        self.assertIn("discovery found 2", result["reason"])

    def test_parallel_fails_when_changes_in_two_files_cancel_out(self):
        head = "import sys\nclass T(unittest.TestCase):\n    def test_a(self): pass\n"
        result = self.parallel({
            "test_a.py": head + "if '-c' in sys.argv:\n    T.test_b = T.test_a\n",
            "test_b.py": head + "if '-c' not in sys.argv:\n    T.test_b = T.test_a\n",
        })
        self.assertEqual(result["status"], "FAIL", result)
        self.assertIn("test_a.py: ran 1", result["reason"])
        self.assertIn("test_b.py: ran 2", result["reason"])

    def test_parallel_counts_a_shared_skipped_class_once_per_file(self):
        result = self.parallel({
            "test_a.py": (
                "class F(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls): raise unittest.SkipTest('x')\n"
                "    def test_a(self): pass\n"
            ),
            "test_b.py": "from test_a import F\n" + self.PASSING,
        })
        self.assertEqual(result["status"], "PASS", result)
        self.assertEqual(result["test_count"], 2)

    def test_parallel_fails_when_no_tests_ran(self):
        for files in ({}, {"test_a.py": ""}):
            with self.subTest(files=files):
                self.assertEqual(self.parallel(files)["status"], "FAIL")

    @unittest.skipUnless(shutil.which("ps"), "ps is needed to follow descendants into new sessions")
    def test_interrupted_parallel_run_leaves_no_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "pid"
            grandchild = (
                "import subprocess, sys, time\n"
                "from pathlib import Path\n"
                "class T(unittest.TestCase):\n"
                "    def test_x(self):\n"
                "        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
                f"        Path({str(marker)!r} + '.new').write_text(str(child.pid))\n"
                f"        Path({str(marker)!r} + '.new').rename({str(marker)!r})\n"
                "        time.sleep(60)\n"
            )
            (Path(directory) / "test_a.py").write_text("import unittest\n" + grandchild, encoding="utf-8")
            driver = (
                "import importlib.util, os, sys\nfrom pathlib import Path\n"
                f"spec = importlib.util.spec_from_file_location('fv', {str(SCRIPT)!r})\n"
                "fv = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(fv)\n"
                f"fv._parallel_acceptance('x', sys.executable, tests=Path({directory!r}), environment=dict(os.environ), jobs=2)\n"
            )
            for number in (signal.SIGINT, signal.SIGTERM):
                with self.subTest(signal=number.name):
                    marker.unlink(missing_ok=True)
                    process = subprocess.Popen(
                        [sys.executable, "-B", "-c", driver],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    try:
                        deadline = time.monotonic() + 30
                        while not marker.exists() and time.monotonic() < deadline:
                            time.sleep(0.05)
                        pid = int(marker.read_text())
                        process.send_signal(number)
                        self.assertNotEqual(process.wait(timeout=30), 0)
                    finally:
                        process.kill()
                        process.wait()
                    self.assert_exited(pid)

    def test_timeout_without_ps_kills_the_group_and_restores_the_handlers(self):
        before = [signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)]
        real_run = subprocess.run

        def without_ps(command, *args, **kwargs):
            if command[0] == "ps":
                raise FileNotFoundError("ps")
            return real_run(command, *args, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "pid"
            # The child stays in the test's process group, which is killed even without ps.
            source = (
                "import subprocess, sys, time\nfrom pathlib import Path\n"
                "class T(unittest.TestCase):\n    def test_x(self):\n"
                "        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                f"        Path({str(marker)!r}).write_text(str(child.pid))\n"
                "        time.sleep(60)\n"
            )
            started = time.monotonic()
            with patch.object(self.contract.subprocess, "run", without_ps):
                result = self.parallel({"test_a.py": self.PASSING, "test_bad.py": source}, timeout=5)
            pid = int(marker.read_text())
        if shutil.which("ps"):
            self.assert_exited(pid)
        self.assertEqual(result["status"], "FAIL", result)
        self.assertIn("test_bad.py: timed out", result["reason"])
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(
            [signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)], before
        )

    def test_parallel_ignores_discovery_text_printed_by_a_test_module(self):
        for stream in ("stdout", "stderr"):
            with self.subTest(stream):
                printed = f"import sys\nprint('discovery=not json', file=sys.{stream})\n"
                result = self.parallel({"test_a.py": printed + self.PASSING})
                self.assertEqual(result["status"], "PASS", result)

    def test_one_job_keeps_the_single_discover_command(self):
        with patch.object(self.contract.shutil, "which", return_value=None), \
                patch.object(self.contract, "_parallel_acceptance") as parallel:
            default, one = [], []
            for calls, options in ((default, {}), (one, {"jobs": 1})):
                self.contract.run_contract(
                    which=lambda name: "/fake/python3.14" if name == "python3.14" else None,
                    runner=self.fake_runner(calls), environment={"PATH": ""}, **options,
                )
            parallel.assert_not_called()
        self.assertEqual(default, one)
        self.assertEqual(one[-1][0], [
            "/fake/python3.14", "-W", "error::ResourceWarning", "-m", "unittest",
            "discover", "-s", str(ROOT / "tests"), "-p", "test_*.py", "-v",
        ])


if __name__ == "__main__":
    unittest.main()
