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
import contextlib
import importlib.machinery
import importlib.util
import io
import factory
import factory.cli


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
        for directory in (root / "launcher", root / "factory"):
            directory.mkdir(parents=True, exist_ok=True)
        for relative in sorted(self_host._RUNTIME_EXECUTABLE_FILES | self_host._RUNTIME_SOURCE_FILES):
            source = PLUGIN_ROOT / relative
            destination = root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
        (root / "launcher" / "factory").chmod(0o755)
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
        command.extend((str(root / "launcher" / "factory"), *arguments))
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
            [str(root / "launcher" / "factory"), *arguments],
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
            "import sys; raise SystemExit(0 if sys.version_info[:2] in ((3, 12), (3, 14)) "
            "and sys.flags.isolated and sys.flags.no_site "
            "and sys.flags.dont_write_bytecode and sys.dont_write_bytecode else 1)"
        )
        for name in ("python3.14", "python3.12", "python3"):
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
        self.assertGreaterEqual(tuple(map(int, identity["python"]["python_version"].split("."))), (3, 12))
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


# Which Python versions run Factory itself: 3.12 and 3.14 (issue #150).
ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "factory"
LAUNCHER = PLUGIN / "launcher" / "factory"


def load_script(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    with patch.object(sys, "dont_write_bytecode", True):
        loader.exec_module(module)
    return module


def support_environment(**extra):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    environment.update(extra)
    return environment


def run_clean(command, **environment):
    return subprocess.run(
        command, env=support_environment(**environment), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False,
    )


class PluginLayoutTests(unittest.TestCase):
    def test_plugin_has_no_top_level_bin_directory(self) -> None:
        # claude.ai and Cowork refuse a plugin that has one; Claude Code does not.
        self.assertFalse((ROOT / "plugins" / "factory" / "bin").exists())


class DeclarationTests(unittest.TestCase):
    def test_every_declaration_names_only_312_and_314(self):
        launcher = load_script("factory_launcher_for_support", LAUNCHER)
        verify = load_script("factory_verify_for_support", ROOT / "scripts" / "factory_verify.py")
        self.assertEqual(factory.SUPPORTED_PYTHON, ((3, 12), (3, 14)))
        self.assertEqual(launcher._SUPPORTED_INTERPRETER_NAMES, ("python3.14", "python3.12"))
        self.assertEqual(verify.SUPPORTED_PYTHON, ("3.12", "3.14"))


class PackageEntryTests(unittest.TestCase):
    def check(self, version):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                factory.check_python(version)
                code = None
            except SystemExit as exc:
                code = exc.code
        self.assertEqual(stdout.getvalue(), "")
        return code, stderr.getvalue()

    def test_supported_versions_are_silent(self):
        for version in ((3, 12, 0), (3, 14, 3)):
            self.assertEqual(self.check(version), (None, ""))

    def test_unsupported_newer_versions_warn_and_continue(self):
        for version in ((3, 13, 1), (3, 15, 0)):
            code, stderr = self.check(version)
            self.assertIsNone(code)
            self.assertIn("warning", stderr)
            self.assertIn("3.12 and 3.14", stderr)

    def test_older_versions_stop_with_the_fix(self):
        code, stderr = self.check((3, 11, 9))
        self.assertEqual(code, 2)
        for text in ("3.11.9", "3.12 and 3.14", "python3.14", "python3.12"):
            self.assertIn(text, stderr)


class LauncherLogicTests(unittest.TestCase):
    def setUp(self):
        self.launcher = load_script("factory_launcher_for_logic", LAUNCHER)

    def test_reexec_tries_314_before_312_and_checks_the_real_version(self):
        probed, executed = [], []

        def probe(command, **_kwargs):
            probed.append((command[0], command[-1]))
            # The file named python3.14 is really something else.
            return subprocess.CompletedProcess(command, 1 if command[0] == "/x/python3.14" else 0)

        candidates = [((3, 14), Path("/x/python3.14")), ((3, 12), Path("/x/python3.12"))]
        with patch.object(self.launcher, "_trusted_interpreter_candidates", return_value=candidates), \
                patch.object(self.launcher.subprocess, "run", probe), \
                patch.object(self.launcher.os, "execv", lambda path, argv: executed.append(path)):
            with self.assertRaises(self.launcher._RunnerRefused):
                self.launcher._reexec_with_supported_interpreter(LAUNCHER, PLUGIN, [])
        self.assertEqual([path for path, _ in probed], ["/x/python3.14", "/x/python3.12"])
        self.assertIn("== (3, 14)", probed[0][1])
        self.assertIn("== (3, 12)", probed[1][1])
        self.assertEqual(executed, ["/x/python3.12"])

    def test_probe_rejects_an_interpreter_of_another_version(self):
        here = Path(sys.executable).resolve()
        actual = sys.version_info[:2]
        other = (3, 14) if actual != (3, 14) else (3, 12)
        self.assertTrue(self.launcher._candidate_supports_isolated_runner(here, actual))
        self.assertFalse(self.launcher._candidate_supports_isolated_runner(here, other))

    def test_only_a_versioned_command_name_counts_as_explicit(self):
        for command, explicit in (("python3", False), ("/usr/bin/python3", False),
                                  ("python3.11", True), ("/opt/bin/python3.9", True)):
            with patch.object(self.launcher.sys, "orig_argv", [command], create=True):
                self.assertEqual(self.launcher._explicitly_named(), explicit, command)

    def test_unsupported_newer_version_runs_and_warns_on_stderr_only(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(self.launcher.sys, "version_info", (3, 13, 2)), \
                patch.object(self.launcher.sys, "argv", ["factory", "workflow"]), \
                patch.object(self.launcher.sys, "path", list(sys.path)), \
                patch.object(self.launcher, "_trusted_flags", return_value=False), \
                patch.object(factory.cli, "main", return_value=0) as main, \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(self.launcher.main(), 0)
        main.assert_called_once_with(["workflow"])
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("warning", stderr.getvalue())


@unittest.skipUnless(os.name == "posix" and shutil.which("python3.11") and shutil.which("python3.12"),
                     "needs a real 3.11 (below the floor) and 3.12")
class OldInterpreterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.bin = Path(temporary.name)
        self.old = shutil.which("python3.11")

    def assert_stops(self, result):
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("Traceback", result.stderr)
        for text in ("3.12 and 3.14", "python3.14", "python3.12"):
            self.assertIn(text, result.stderr)

    def path_with(self, **links):
        for name, target in links.items():
            (self.bin / name.replace("_", ".")).symlink_to(target)
        env = shutil.which("env")
        (self.bin / "env").symlink_to(env)
        return str(self.bin)

    def test_module_entries_stop_clearly(self):
        for module in ("factory", "factory.cli", "factory.knowledge", "factory.evidence_learning"):
            with self.subTest(module=module):
                self.assert_stops(run_clean([self.old, "-B", "-m", module, "--help"], PYTHONPATH=str(PLUGIN)))

    def test_plain_and_explicitly_named_old_interpreter_is_not_replaced(self):
        path = self.path_with(python3_12=shutil.which("python3.12"))
        for flags in (["-B"], ["-I", "-S", "-B"]):
            with self.subTest(flags=flags):
                self.assert_stops(run_clean([self.old, *flags, str(LAUNCHER), "--help"], PATH=path))

    def test_old_python3_restarts_with_an_installed_312(self):
        path = self.path_with(python3=self.old, python3_12=shutil.which("python3.12"))
        result = run_clean([str(LAUNCHER), "self-host", "identity"], PATH=path)
        self.assertEqual(result.returncode, 0, result.stderr)
        version = json.loads(result.stdout)["python"]["python_version"]
        self.assertTrue(version.startswith("3.12."), version)

    def test_skill_style_old_python3_restarts_with_an_installed_312(self):
        path = self.path_with(python3=self.old, python3_12=shutil.which("python3.12"))
        command = [str(self.bin / "python3"), str(LAUNCHER)]
        result = run_clean([*command, "--help"], PATH=path)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage:", result.stdout)

        scoped = run_clean([*command, "self-host", "identity"], PATH=path)
        self.assertEqual(scoped.returncode, 2)
        self.assertEqual(scoped.stdout, "")
        self.assertIn("-I -S -B at process start", scoped.stderr)

    def test_operator_scripts_stop_clearly(self):
        scripts = sorted((ROOT / "scripts").glob("*.py"))
        self.assertTrue(scripts)
        for script in scripts:
            if script.name == "factory_doctor.py":
                continue  # It reports the version instead of stopping.
            with self.subTest(script=script.name):
                self.assert_stops(run_clean([self.old, "-B", str(script), "--help"]))

    def test_operator_scripts_leave_no_bytecode_in_the_plugin(self):
        # Scoped self-host refuses a plugin that contains __pycache__.
        for name in ("scripts", "plugins/factory"):
            shutil.copytree(ROOT / name, self.bin / name, ignore=shutil.ignore_patterns("__pycache__"))
        for script in sorted((self.bin / "scripts").glob("*.py")):
            with self.subTest(script=script.name):
                # run_metrics takes no options; none of these needs one to import the package.
                run_clean([sys.executable, str(script), "--help"], PATH=os.environ.get("PATH", ""))
                self.assertEqual(list((self.bin / "plugins").rglob("__pycache__")), [])

    def test_old_python3_without_a_supported_one_stops_clearly(self):
        path = self.path_with(python3=self.old, python3_14=self.old)
        self.assert_stops(run_clean([str(LAUNCHER), "--help"], PATH=path))


class ScriptTests(unittest.TestCase):
    def test_doctor_reports_unsupported_and_unverified_versions(self):
        doctor = load_script("factory_doctor_for_support", ROOT / "scripts" / "factory_doctor.py")
        for version, status in (((3, 11, 9), "unsupported"), ((3, 12, 1), "available"),
                                ((3, 13, 1), "unverified"), ((3, 14, 0), "available"),
                                ((3, 15, 0), "unverified")):
            with self.subTest(version=version):
                check = doctor._python_check(version)
                self.assertEqual(check["status"], status)
                self.assertEqual("detail" in check, status != "available")
                if status != "available":
                    self.assertIn("3.12 and 3.14", check["detail"])

    def test_packaged_operator_check_follows_the_doctor_rule(self):
        operators = load_script("operator_smoke_for_support", ROOT / "scripts" / "operator_smoke.py")
        doctor = load_script("factory_doctor_for_operators", ROOT / "scripts" / "factory_doctor.py")
        for version in ((3, 11, 9), (3, 12, 1), (3, 13, 1), (3, 14, 0), (3, 15, 0)):
            with self.subTest(version=version), patch.object(sys, "version_info", version):
                self.assertEqual(operators._expected_python(), doctor._python_check(version))

    def test_smoke_identity_floor_is_312(self):
        with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            smoke = load_script("factory_smoke_for_support", ROOT / "scripts" / "factory_package_smoke.py")
        def result(version):
            return subprocess.CompletedProcess([], 0, json.dumps({"runner_sha256": "a" * 64, "python": {
                "python_version": version, "isolated": True, "no_site": True, "dont_write_bytecode": True}}), "")
        smoke._verify_self_host_identity(result("3.12.0"))
        with self.assertRaisesRegex(smoke.SmokeError, "3.12"):
            smoke._verify_self_host_identity(result("3.11.9"))


if __name__ == "__main__":
    unittest.main()
