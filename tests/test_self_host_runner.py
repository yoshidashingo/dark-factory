import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import self_host
from factory.sources import Repository
from factory.state import Store


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = REPOSITORY_ROOT / "plugins" / "factory"


class SelfHostRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp_root = Path(tempfile.mkdtemp(prefix="factory-runner-test-"))
        self.addCleanup(shutil.rmtree, self.temp_root, ignore_errors=True)
        self.interpreter_alias_dir = self.temp_root / "interpreter-aliases"
        self.interpreter_alias_dir.mkdir()
        (self.interpreter_alias_dir / "python3").symlink_to(
            Path(sys.executable).resolve(strict=True)
        )

    def copy_runner(self, name="runner"):
        root = self.temp_root / name
        for directory in (root / "bin", root / "factory"):
            directory.mkdir(parents=True, exist_ok=True)
        for relative in sorted(self_host._RUNTIME_EXECUTABLE_FILES | self_host._RUNTIME_SOURCE_FILES):
            source = PLUGIN_ROOT / relative
            destination = root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
        (root / "bin" / "factory").chmod(0o755)
        return root

    def clean_environment(self):
        environment = os.environ.copy()
        environment.pop("PYTHONHOME", None)
        environment.pop("PYTHONPATH", None)
        environment.pop("PYTHONDONTWRITEBYTECODE", None)
        interpreter_dir = str(Path(sys.executable).resolve(strict=True).parent)
        environment["PATH"] = os.pathsep.join(
            (
                str(self.interpreter_alias_dir),
                interpreter_dir,
                environment.get("PATH", ""),
            )
        )
        return environment

    def run_runner(self, root, *arguments, environment=None, isolated=False):
        command = [sys.executable]
        if isolated:
            command.extend(("-I", "-S", "-B"))
        command.extend((str(root / "bin" / "factory"), *arguments))
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment or self.clean_environment(),
            timeout=30,
            check=False,
        )
        return result

    def run_executable(self, root, *arguments, environment=None):
        result = subprocess.run(
            [str(root / "bin" / "factory"), *arguments],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment or self.clean_environment(),
            timeout=30,
            check=False,
        )
        return result

    def test_business_rule_and_evidence_learning_modules_are_protected_runtime_sources(self):
        for module in ("business_rules", "evidence_learning"):
            with self.subTest(module=module):
                protected_path = f"plugins/factory/factory/{module}.py"
                runtime_path = f"factory/{module}.py"
                self.assertIn(protected_path, self_host._EXECUTION_MODULE_PATHS)
                self.assertIn(runtime_path, self_host._RUNTIME_SOURCE_FILES)
                self.assertEqual(self_host.classify_self_host_path(protected_path), "execution")

    @staticmethod
    def has_supported_interpreter_on_path(environment):
        probe = (
            "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) "
            "and sys.flags.isolated and sys.flags.no_site "
            "and sys.flags.dont_write_bytecode and sys.dont_write_bytecode else 1)"
        )
        for name in ("python3.14", "python3.13", "python3.12", "python3.11", "python3"):
            candidate = shutil.which(name, path=environment.get("PATH"))
            if candidate is None:
                continue
            result = subprocess.run(
                [candidate, "-I", "-S", "-B", "-c", probe],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=environment,
                timeout=10,
                check=False,
            )
            if result.returncode == 0:
                return True
        return False

    def test_isolated_launcher_and_explicit_python_flags_load_registered_sources(self):
        root = self.copy_runner()
        result = self.run_executable(root, "self-host", "identity")
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        identity = json.loads(result.stdout.decode("utf-8", "strict"))
        self.assertEqual(set(identity), {"runner_sha256", "python"})
        self.assertEqual(len(identity["runner_sha256"]), 64)
        self.assertTrue(identity["python"]["isolated"])
        self.assertTrue(identity["python"]["no_site"])
        self.assertTrue(identity["python"]["dont_write_bytecode"])
        self.assertNotIn(str(root), result.stdout.decode("utf-8", "replace"))
        self.assertFalse((root / "factory" / "__pycache__").exists())

        explicit = self.run_runner(root, "self-host", "identity", isolated=True)
        self.assertEqual(explicit.returncode, 0, explicit.stderr.decode("utf-8", "replace"))
        self.assertEqual(json.loads(explicit.stdout), identity)

        plain_python = self.run_runner(root, "self-host", "identity")
        self.assertEqual(plain_python.returncode, 2)
        self.assertIn(b"-I -S -B at process start", plain_python.stderr)

    def test_direct_identity_uses_a_supported_interpreter_from_the_existing_path(self):
        root = self.copy_runner("default-path-runner")
        environment = os.environ.copy()
        environment.pop("PYTHONHOME", None)
        environment.pop("PYTHONPATH", None)
        environment.pop("PYTHONDONTWRITEBYTECODE", None)
        if not self.has_supported_interpreter_on_path(environment):
            self.skipTest("no supported Python interpreter is available on the existing PATH")

        result = self.run_executable(
            root, "self-host", "identity", environment=environment
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        identity = json.loads(result.stdout.decode("utf-8", "strict"))
        self.assertEqual(set(identity), {"runner_sha256", "python"})
        self.assertGreaterEqual(tuple(map(int, identity["python"]["python_version"].split("."))), (3, 11))
        self.assertTrue(identity["python"]["isolated"])
        self.assertTrue(identity["python"]["no_site"])
        self.assertTrue(identity["python"]["dont_write_bytecode"])
        self.assertNotIn(str(root), result.stdout.decode("utf-8", "replace"))
        self.assertFalse((root / "factory" / "__pycache__").exists())

    def test_direct_ordinary_status_uses_a_supported_interpreter_from_the_existing_path(self):
        runner_root = self.copy_runner("status-runner")
        repo_root = self.temp_root / "status-repository"
        repo_root.mkdir()
        (repo_root / "README.md").write_text("temporary runner status fixture\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(repo_root)], check=True)
        subprocess.run(["git", "-C", str(repo_root), "add", "README.md"], check=True)
        git_environment = os.environ.copy()
        git_environment.update(
            {
                "GIT_AUTHOR_NAME": "Factory Test",
                "GIT_AUTHOR_EMAIL": "factory-test@example.invalid",
                "GIT_COMMITTER_NAME": "Factory Test",
                "GIT_COMMITTER_EMAIL": "factory-test@example.invalid",
            }
        )
        subprocess.run(
            [
                "git", "-C", str(repo_root), "-c", "user.name=Factory Test",
                "-c", "user.email=factory-test@example.invalid", "commit", "-q", "-m", "test fixture",
            ],
            env=git_environment,
            check=True,
        )
        repository = Repository(repo_root)
        run_id = Store(repository.state_dir).create(repository.revision)

        environment = os.environ.copy()
        environment.pop("PYTHONHOME", None)
        environment.pop("PYTHONPATH", None)
        environment.pop("PYTHONDONTWRITEBYTECODE", None)
        if not self.has_supported_interpreter_on_path(environment):
            self.skipTest("no supported Python interpreter is available on the existing PATH")

        result = self.run_executable(
            runner_root,
            "status",
            "--repo",
            str(repo_root),
            "--run",
            run_id,
            environment=environment,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        status = json.loads(result.stdout.decode("utf-8", "strict"))
        self.assertEqual(status["run_id"], run_id)
        self.assertEqual(status["status"]["run_id"], run_id)
        self.assertFalse((runner_root / "factory" / "__pycache__").exists())

    def test_same_runner_and_interpreter_have_stable_fingerprint_across_install_paths(self):
        first = self.copy_runner("extracted")
        second = self.copy_runner("installed")
        first_result = self.run_runner(first, "self-host", "identity", isolated=True)
        second_result = self.run_runner(second, "self-host", "identity", isolated=True)
        self.assertEqual(first_result.returncode, 0, first_result.stderr.decode("utf-8", "replace"))
        self.assertEqual(second_result.returncode, 0, second_result.stderr.decode("utf-8", "replace"))
        self.assertEqual(json.loads(first_result.stdout), json.loads(second_result.stdout))

    def test_isolated_runner_ignores_pythonpath_and_does_not_load_sitecustomize(self):
        root = self.copy_runner()
        shadow = self.temp_root / "shadow"
        shadow.mkdir()
        marker = self.temp_root / "shadow-loaded.txt"
        (shadow / "json.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('loaded')\n",
            encoding="utf-8",
        )
        (shadow / "sitecustomize.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('site')\n",
            encoding="utf-8",
        )
        environment = self.clean_environment()
        environment["PYTHONPATH"] = str(shadow)
        result = self.run_runner(
            root, "self-host", "identity", environment=environment, isolated=True
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        self.assertFalse(marker.exists())

    def test_existing_pyc_and_subpackages_are_rejected_before_execution(self):
        pyc_root = self.copy_runner("pyc-runner")
        cache_dir = pyc_root / "factory" / "__pycache__"
        cache_dir.mkdir()
        pyc_marker = self.temp_root / "pyc-ran.txt"
        (cache_dir / "branch.cpython-314.pyc").write_bytes(
            f"# inert sentinel: {pyc_marker}".encode("utf-8")
        )
        rejected_pyc = self.run_runner(pyc_root, "self-host", "identity", isolated=True)
        self.assertEqual(rejected_pyc.returncode, 2)
        self.assertIn(b"refused", rejected_pyc.stderr)
        self.assertFalse(pyc_marker.exists())

        subpackage_root = self.copy_runner("subpackage-runner")
        marker = self.temp_root / "subpackage-ran.txt"
        extra = subpackage_root / "factory" / "extra"
        extra.mkdir()
        (extra / "__init__.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('loaded')\n",
            encoding="utf-8",
        )
        rejected_subpackage = self.run_runner(
            subpackage_root, "self-host", "identity", isolated=True
        )
        self.assertEqual(rejected_subpackage.returncode, 2)
        self.assertIn(b"refused", rejected_subpackage.stderr)
        self.assertFalse(marker.exists())

    def test_unregistered_module_and_root_shadow_are_rejected(self):
        module_root = self.copy_runner("module-runner")
        module_marker = self.temp_root / "module-ran.txt"
        (module_root / "factory" / "future.py").write_text(
            f"from pathlib import Path\nPath({str(module_marker)!r}).write_text('loaded')\n",
            encoding="utf-8",
        )
        rejected_module = self.run_runner(module_root, "self-host", "identity", isolated=True)
        self.assertEqual(rejected_module.returncode, 2)
        self.assertIn(b"refused", rejected_module.stderr)
        self.assertFalse(module_marker.exists())

        shadow_root = self.copy_runner("root-shadow-runner")
        shadow_marker = self.temp_root / "root-shadow-ran.txt"
        (shadow_root / "json.py").write_text(
            f"from pathlib import Path\nPath({str(shadow_marker)!r}).write_text('loaded')\n",
            encoding="utf-8",
        )
        rejected_shadow = self.run_runner(shadow_root, "self-host", "identity", isolated=True)
        self.assertEqual(rejected_shadow.returncode, 2)
        self.assertIn(b"Python shadow", rejected_shadow.stderr)
        self.assertFalse(shadow_marker.exists())

    def test_origin_mismatch_is_rejected(self):
        root = self_host._runtime_root()
        files = self_host._runner_runtime_files(root, isolated=False)
        name = "factory.unregistered"
        wrong = types.SimpleNamespace(
            __file__=str(root / "factory" / "unregistered.py"),
            __spec__=types.SimpleNamespace(origin=str(root / "factory" / "unregistered.py")),
        )
        with patch.dict(sys.modules, {name: wrong}):
            with self.assertRaisesRegex(self_host.SelfHostError, "origin differs"):
                self_host._validate_loaded_runner_modules(root, files, isolated=False)

    def test_unscoped_python_invocation_keeps_standard_import_cache_behavior(self):
        root = self.copy_runner()
        environment = self.clean_environment()
        result = self.run_runner(root, "--help", environment=environment)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        cache_dir = root / "factory" / "__pycache__"
        self.assertTrue(cache_dir.is_dir())

        direct_help = self.run_executable(root, "--help", environment=environment)
        self.assertEqual(
            direct_help.returncode,
            0,
            direct_help.stderr.decode("utf-8", "replace"),
        )

        identity = self.run_runner(
            root, "self-host", "identity", environment=environment, isolated=True
        )
        self.assertEqual(identity.returncode, 2)
        self.assertIn(b"refused", identity.stderr)
        self.assertTrue(cache_dir.is_dir())


if __name__ == "__main__":
    unittest.main()
