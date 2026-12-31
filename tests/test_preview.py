import ast
import http.client
import json
import math
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from factory import cli, conditions, preview
from factory.agents import STOP_REQUESTED
from factory.preview import (
    PreviewDeployment,
    PreviewError,
    PreviewStoppedError,
    _HEALTH_PROBE,
    _IMAGE_ID_RE,
    _PROXY_REQUEST,
    _bounded_process,
    _docker_environment,
    _image_reference,
    _local_socket,
    deployment,
    load_recipe,
    normalize_recipe,
    _validate_image_config,
)


def _recipe(*, checks=None, argv=None, image="python:3.12-slim"):
    return {
        "version": 1,
        "image": image,
        "argv": argv
        or [
            "python3",
            "-I",
            "-m",
            "http.server",
            "8765",
            "--bind",
            "127.0.0.1",
            "--directory",
            "/workspace",
        ],
        "port": 8765,
        "health_path": "/",
        "checks": checks or [],
    }


_CHECK = [{"id": "one", "category": "static", "description": "one", "argv": ["x"]}]


class PreviewRecipeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "target-repo"
        self.root.mkdir()
        self.recipe_path = Path(self.temporary.name) / "preview-recipe.json"

    def write_recipe(self, value):
        self.recipe_path.write_text(json.dumps(value), encoding="utf-8")
        return self.recipe_path

    def test_loads_operator_recipe_outside_repo_and_normalizes_timeout(self):
        recipe = _recipe(
            checks=[
                {
                    "id": "static-compile",
                    "category": "static",
                    "description": "Check the exported Python source without network access.",
                    "argv": ["python3", "-I", "-m", "compileall", "-q", "/workspace"],
                }
            ]
        )
        normalized = load_recipe(self.write_recipe(recipe), self.root)
        self.assertEqual(normalized["image"], "python:3.12-slim")
        self.assertEqual(normalized["checks"][0]["timeout_seconds"], 30.0)
        self.assertEqual(normalized["checks"][0]["argv"], recipe["checks"][0]["argv"])
        self.assertEqual(list(normalized), ["version", "image", "argv", "port", "health_path", "checks"])

    def test_recipe_inside_repo_duplicate_keys_and_symlink_are_rejected(self):
        inside = self.root / "recipe.json"
        inside.write_text(json.dumps(_recipe()), encoding="utf-8")
        with self.assertRaisesRegex(PreviewError, "outside"):
            load_recipe(inside, self.root)

        self.recipe_path.write_text('{"version":1,"version":1}', encoding="utf-8")
        with self.assertRaisesRegex(PreviewError, "duplicate"):
            load_recipe(self.recipe_path, self.root)

        self.recipe_path.unlink()
        self.recipe_path.symlink_to(inside)
        with self.assertRaisesRegex(PreviewError, "symlink"):
            load_recipe(self.recipe_path, self.root)

    def test_recipe_errors_are_built_only_from_field_names_positions_and_limits(self):
        # The CLI prints these messages, so no code path may format a recipe value into one.
        functions = {
            node.name: node
            for module in (preview, conditions)
            for node in ast.parse(Path(module.__file__).read_text(encoding="utf-8")).body
            if isinstance(node, ast.FunctionDef)
        }
        reached, pending = set(), ["_load_recipe", "normalize"]
        while pending:
            name = pending.pop()
            if name in reached:
                continue
            reached.add(name)
            pending += [
                node.id for node in ast.walk(functions[name]) if isinstance(node, ast.Name) and node.id in functions
            ]
        self.assertLessEqual(
            {"normalize_recipe", "_argv", "_safe_text", "_acceptance_contract", "_regression_paths"}, reached
        )
        raised = 0
        for name in reached:
            for node in ast.walk(functions[name]):
                if isinstance(node, ast.FormattedValue):
                    text = ast.unparse(node.value)
                    self.assertRegex(text, r"\A(label|index|field|max_length|MAX_[A-Z_]+)\Z", name)
                if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                    raised += 1
                    (argument,) = node.exc.args
                    if ast.unparse(argument) == "str(exc)":
                        self.assertEqual(name, "_acceptance_contract")  # A ConditionError, checked here too.
                    else:
                        self.assertIsInstance(argument, (ast.Constant, ast.JoinedStr), name)
                if isinstance(node, (ast.For, ast.comprehension)) and "index" in ast.unparse(node.target):
                    self.assertTrue(ast.unparse(node.iter).startswith("enumerate("), name)
                if isinstance(node, ast.Call) and ast.unparse(node.func) in {
                    "_safe_text", "_argv", "_contract_text", "_acceptance_contract", "_regression_paths",
                    "conditions.normalize", "text",
                }:
                    label = node.args[1]
                    self.assertTrue(
                        isinstance(label, (ast.Constant, ast.JoinedStr)) or ast.unparse(label) == "label", name
                    )
        self.assertGreater(raised, 40)

    def test_unparseable_recipes_are_refused_as_recipe_errors(self):
        for text in ("[" * 60_000, '{"version": ' + "9" * 5_000 + "}", "{"):
            with self.subTest(length=len(text)):
                self.recipe_path.write_text(text, encoding="utf-8")
                with self.assertRaisesRegex(preview.RecipeError, "valid UTF-8 JSON"):
                    load_recipe(self.recipe_path, self.root)

    def test_recipe_rejects_bad_schema_and_untrusted_command_data(self):
        invalid = []
        item = _recipe()
        item["version"] = True
        invalid.append(item)
        item = _recipe()
        item["port"] = True
        invalid.append(item)
        item = _recipe()
        item["health_path"] = "//example.invalid/"
        invalid.append(item)
        item = _recipe()
        item["argv"] = ["python3", "-c", "password=synthetic-value"]
        invalid.append(item)
        item = _recipe(checks=[{"id": "same", "category": "static", "description": "one", "argv": ["true"]}])
        item["checks"].append(dict(item["checks"][0], description="two"))
        invalid.append(item)
        item = _recipe(checks=[{"id": "bad", "category": [], "description": "one", "argv": ["true"]}])
        invalid.append(item)

        for recipe in invalid:
            with self.subTest(recipe=recipe), self.assertRaises(PreviewError):
                normalize_recipe(recipe)

    def test_startup_and_check_argv_reject_url_userinfo(self):
        credential_url = "https://user:opaque@registry.invalid"
        startup = _recipe()
        startup["argv"].append(credential_url)
        with self.assertRaisesRegex(PreviewError, "credential-like"):
            normalize_recipe(startup)

        check = _recipe(
            checks=[
                {
                    "id": "url-credential",
                    "category": "static",
                    "description": "Reject URL userinfo in check argv.",
                    "argv": ["python3", "-c", f"registry={credential_url}"],
                }
            ]
        )
        with self.assertRaisesRegex(PreviewError, "credential-like"):
            normalize_recipe(check)

    def test_image_references_are_syntax_checked_and_include_digest_forms(self):
        image_id = "sha256:" + "a" * 64
        self.assertEqual(_image_reference("python:3.12-slim"), "python:3.12-slim")
        self.assertEqual(_image_reference(image_id), image_id)
        self.assertEqual(
            _image_reference(f"ghcr.io/example/app:preview@{image_id}"),
            f"ghcr.io/example/app:preview@{image_id}",
        )
        for bad in (
            "https://registry.invalid/app:latest",
            "-python:latest",
            "Python:latest",
            "python@sha256:bad",
            "ghcr.io//example/app:latest",
            "localhost:99999/app:dev",
            "python:tag with spaces",
        ):
            with self.subTest(bad=bad), self.assertRaises(PreviewError):
                _image_reference(bad)

    def test_image_metadata_rejects_extra_volumes_and_url_credentials(self):
        _validate_image_config({"Env": ["PATH=/usr/local/bin", "HOME=/tmp"], "Volumes": None})
        bad_configs = (
            {"Env": ["DATABASE_URL=postgres://user:synthetic-password@db.invalid/app"]},
            {"Env": ["REDIS_URL=redis://:synthetic-password@cache.invalid/0"]},
            {"Env": ["SESSION_COOKIE=synthetic-value"]},
            {"Env": [], "Volumes": {"/data": {}}},
        )
        for config in bad_configs:
            with self.subTest(config=config), self.assertRaises(PreviewError):
                _validate_image_config(config)

    def test_snapshot_rejects_symlinks_git_metadata_hard_links_and_oversized_files(self):
        snapshot = Path(self.temporary.name) / "snapshot"
        snapshot.mkdir()
        (snapshot / "index.html").write_text("ok", encoding="utf-8")
        self.assertEqual(PreviewDeployment(snapshot, _recipe()).snapshot, snapshot.resolve())

        linked = snapshot / "linked"
        linked.symlink_to(snapshot / "index.html")
        with self.assertRaisesRegex(PreviewError, "symlinked"):
            PreviewDeployment(snapshot, _recipe())
        linked.unlink()

        git_dir = snapshot / ".git"
        git_dir.mkdir()
        with self.assertRaisesRegex(PreviewError, "Git metadata"):
            PreviewDeployment(snapshot, _recipe())
        git_dir.rmdir()

        hardlink = snapshot / "hardlink"
        os.link(snapshot / "index.html", hardlink)
        with self.assertRaisesRegex(PreviewError, "hard links"):
            PreviewDeployment(snapshot, _recipe())
        hardlink.unlink()
        with patch("factory.preview.MAX_SNAPSHOT_BYTES", 1):
            with self.assertRaisesRegex(PreviewError, "size limits"):
                PreviewDeployment(snapshot, _recipe())

    def test_docker_environment_drops_connection_overrides(self):
        with patch.dict(
            os.environ,
            {
                "DOCKER_HOST": "tcp://remote.invalid:2375",
                "DOCKER_CONTEXT": "remote",
                "DOCKER_CONFIG": "/tmp/explicit-docker-config",
            },
        ):
            environment = _docker_environment()
        self.assertNotIn("DOCKER_HOST", environment)
        self.assertNotIn("DOCKER_CONTEXT", environment)
        self.assertEqual(environment["DOCKER_CONFIG"], "/tmp/explicit-docker-config")

    def test_docker_context_rejects_remote_and_accepts_a_local_socket(self):
        for endpoint in (
            "tcp://docker.example.invalid:2376",
            "ssh://docker.example.invalid",
            "unix://relative/socket",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(PreviewError):
                _local_socket(endpoint)

        socket_path = Path(self.temporary.name) / "docker.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(str(socket_path))
        self.assertEqual(_local_socket(f"unix://{socket_path}"), socket_path.resolve())

    def test_subprocess_capture_is_bounded_and_timeout_is_a_failure(self):
        noisy = _bounded_process(
            [sys.executable, "-c", "print('x' * 10000)"], timeout=2, output_limit=32
        )
        self.assertEqual(noisy["returncode"], 0)
        self.assertTrue(noisy["stdout_truncated"])
        self.assertLessEqual(len(noisy["stdout"].encode("utf-8")), 32)

        timed = _bounded_process(
            [sys.executable, "-c", "import time; time.sleep(2)"], timeout=0.1, output_limit=32
        )
        self.assertTrue(timed["timed_out"])
        self.assertNotEqual(timed["returncode"], 0)

    def test_time_limit_ends_even_when_a_child_holds_the_output(self):
        cases = {
            "command already exited": "sleep 20 & echo $! > \"$1\"; exit 0",
            "child ignores SIGTERM": "(trap '' TERM; sleep 20; sleep 20) & echo $! > \"$1\"; wait",
        }
        for name, script in cases.items():
            with self.subTest(name=name):
                pid_path = Path(self.temporary.name) / "pid"
                started = time.monotonic()
                result = _bounded_process(["sh", "-c", script, "sh", str(pid_path)], timeout=0.5)
                self.assertLess(time.monotonic() - started, 8)
                self.assertTrue(result["timed_out"])
                self._assert_gone(int(pid_path.read_text()))

        # A child in its own session is not stopped, but cannot delay the result.
        child = "import os,sys,time; os.setsid(); print(os.getpid(), flush=True); time.sleep(20)"
        parent = "import subprocess,sys; subprocess.Popen([sys.executable, '-c', sys.argv[1]])"
        started = time.monotonic()
        result = _bounded_process([sys.executable, "-c", parent, child], timeout=2)
        os.kill(int(result["stdout"]), signal.SIGKILL)
        self.assertLess(time.monotonic() - started, 10)
        self.assertTrue(result["timed_out"])

    def _assert_gone(self, pid):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
                # Linux keeps an ended child listed until its new parent collects it.
                if ") Z " in Path(f"/proc/{pid}/stat").read_text(encoding="utf-8"):
                    return
            except ProcessLookupError:
                return
            except OSError:
                pass
            time.sleep(0.02)
        os.kill(pid, signal.SIGKILL)
        self.fail("child process is still running")

    def _fake_docker(self, *, hang, engine="created", crash=False):
        """Put a recording ``docker`` first in PATH; ``hang`` names the slow command.

        ``engine`` says what the Docker Engine does with a hanging ``run``: the
        container exists already (created), appears later (late) or never (never).
        """
        root = Path(self.temporary.name) / f"docker-{hang}-{engine}"
        root.mkdir()
        script = root / "docker"
        script.write_text(
            f"#!{sys.executable}\n"
            f"import pathlib, subprocess, sys, time\nroot = pathlib.Path({str(root)!r})\n"
            f"hang, engine, crash = {hang!r}, {engine!r}, {crash!r}\n"
            + """
args = sys.argv[3:]
kind = args[0] if args[0] != 'exec' else 'check' if '--workdir' in args else 'health'
container = root / 'container'
name = container.read_text() if container.exists() else ''
with (root / 'log').open('a') as log:
    log.write(' '.join([kind, args[-1], name]) + '\\n')
if kind == 'run':
    new = next(a for a in args if a.startswith('--name='))[7:]
    if engine == 'created':
        container.write_text(new)
    elif engine == 'late':
        # The Engine finishes the request although its client is gone.
        code = 'import pathlib,sys,time; time.sleep(2); pathlib.Path(sys.argv[1]).write_text(sys.argv[2])'
        quiet = dict.fromkeys(('stdin', 'stdout', 'stderr'), subprocess.DEVNULL)
        subprocess.Popen([sys.executable, '-c', code, str(container), new], start_new_session=True, **quiet)
if kind == 'stop' and kind != hang and (root / 'hold').exists():
    # Keep the cleanup running until the test has sent its second signal.
    (root / 'stopping').touch()
    limit = time.monotonic() + 6
    while (root / 'hold').exists() and time.monotonic() < limit:
        time.sleep(0.02)
if kind == hang and not (root / 'hanging').exists():
    (root / 'hanging').touch()
    if crash:
        import os
        os.kill(os.getpid(), 9)
    time.sleep(20)
if kind == 'image':
    print('{}' if 'json' in args[-1] else 'sha256:' + 'a' * 64)
elif kind == 'run':
    print('b' * 64)
elif kind == 'health':
    print(200)
elif kind == 'stop' and name:
    print(args[-1])
elif kind == 'stop':
    sys.exit(1)
elif kind == 'rm' and name:
    container.unlink()
    print(args[-1])
elif kind == 'ps' and name:
    if 'id=' + 'b' * 64 in args:
        print('b' * 64, name)
    elif 'name=' + name in args:
        print(name)
""",
            encoding="utf-8",
        )
        script.chmod(0o755)
        environment = dict(os.environ, PATH=f"{root}{os.pathsep}{os.environ['PATH']}")
        patcher = patch("factory.preview._check_local_docker", return_value=("local", "unix:///unused", environment))
        patcher.start()
        self.addCleanup(patcher.stop)
        return root

    def _snapshot(self):
        snapshot = Path(self.temporary.name) / "snapshot"
        snapshot.mkdir(exist_ok=True)
        return snapshot

    def _lose_ownership_when_hanging(self, root):
        stop = threading.Event()

        def lose():
            deadline = time.monotonic() + 10
            while not (root / "hanging").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            stop.set()

        threading.Thread(target=lose, daemon=True).start()
        token = STOP_REQUESTED.set(stop)
        self.addCleanup(STOP_REQUESTED.reset, token)
        return stop

    def test_a_check_after_a_timed_out_check_runs_in_a_new_container(self):
        holdout = Path(self.temporary.name) / "holdout"
        holdout.mkdir()
        (holdout / "a.py").write_text("pass\n", encoding="utf-8")
        checks = [
            {"id": f"check-{name}", "category": "static", "description": "d", "argv": ["tool", name],
             "timeout_seconds": 1}
            for name in ("first", "second", "third")
        ]
        scenario = [dict(checks[0], argv=["python3", "-I", "/factory-holdout/a.py"])]
        root = self._fake_docker(hang="check")
        with PreviewDeployment(self._snapshot(), _recipe(checks=checks), holdout_snapshot=holdout) as opened:
            results = opened.run_checks()
            self.assertEqual([item["passed"] for item in results], [False, True, True])
            (root / "hanging").unlink()
            self.assertFalse(opened.run_checks()[0]["passed"])
            (root / "hanging").unlink()
            self.assertFalse(opened.run_holdout_checks(scenario)[0]["passed"])
            self.assertTrue(opened._runaway_check)
            self.assertTrue(opened.run_holdout_checks(scenario)[0]["passed"])
        log = [line.split() for line in (root / "log").read_text(encoding="utf-8").splitlines()]
        used = [entry[2] for entry in log if entry[0] == "check"]
        # first | second third first | second third scenario | scenario
        self.assertEqual([used.index(name) for name in used], [0, 1, 1, 1, 4, 4, 4, 7])
        self.assertFalse((root / "container").exists())
        self.assertEqual(opened.cleanup_status["status"], "removed")

    def test_a_timed_out_check_ends_the_preview_when_its_container_stays(self):
        checks = [{"id": f"check-{name}", "category": "static", "description": "d", "argv": ["tool", name]}
                  for name in ("first", "second")]
        preview = PreviewDeployment(self._snapshot(), _recipe(checks=checks))
        preview.container_id, preview.context, preview._docker_host = "a" * 64, "local", "unix:///unused"
        calls = []

        def docker(kind, *_args, **_options):
            calls.append(kind)
            present = f"{preview.container_id} {preview.container_name}" if kind == "ps" else ""
            return {"returncode": 0, "stdout": present, "timed_out": kind == "exec"}

        with (
            patch.object(preview, "_docker", side_effect=docker),
            patch("factory.preview._REMOVE_SETTLE_SECONDS", 0.15),
            self.assertRaisesRegex(PreviewError, "timed-out check could not be removed"),
        ):
            preview.run_checks()
        self.assertEqual(calls, ["exec", "stop", "rm", "ps"])

    def test_interrupted_start_waits_for_a_container_that_appears_late(self):
        root = self._fake_docker(hang="run", engine="late")
        self._lose_ownership_when_hanging(root)
        preview = PreviewDeployment(self._snapshot(), _recipe())
        with self.assertRaisesRegex(PreviewError, "stopped because the stage lost"), preview:
            self.fail("the preview must not start")
        self.assertEqual(preview.cleanup_status["status"], "removed")
        time.sleep(2.5)
        self.assertFalse((root / "container").exists())

    def test_interrupted_start_is_not_reported_as_removed_without_evidence(self):
        root = self._fake_docker(hang="run", engine="never")
        self._lose_ownership_when_hanging(root)
        preview = PreviewDeployment(self._snapshot(), _recipe())
        started = time.monotonic()
        with patch("factory.preview._START_SETTLE_SECONDS", 1.0), self.assertRaisesRegex(
            PreviewError, "cleanup could not be confirmed"
        ) as caught, preview:
            self.fail("the preview must not start")
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(preview.cleanup_status["status"], "unknown")
        self.assertEqual(
            caught.exception.preview_leftover, {"container": preview.container_name, "status": "unknown"}
        )

        # A start that Docker refused, or that never began, leaves nothing to wait for.
        refused = {"returncode": 125, "stdout": "", "timed_out": False,
                   "stderr": "docker: Error response from daemon: invalid mount config"}
        for outcome in ([refused], PreviewError("no docker"), PreviewStoppedError("lost", started=False)):
            preview = PreviewDeployment(self._snapshot(), _recipe())
            preview.image_id = "sha256:" + "a" * 64
            with patch.object(preview, "_docker", side_effect=outcome), self.assertRaises(PreviewError):
                preview._start_container()
            self.assertFalse(preview._start_unconfirmed)
        # Without an answer from the Engine the container may still appear.
        for change in ({"timed_out": True}, {"returncode": -9}, {"returncode": 125, "stderr": "error during connect: EOF"},
                       {"returncode": 0, "stdout": "not an ID", "stderr": ""}):
            with self.subTest(change=change):
                with patch.object(preview, "_docker", return_value=dict(refused, **change)), self.assertRaises(PreviewError):
                    preview._start_container()
                self.assertTrue(preview._start_unconfirmed)

    def test_start_whose_client_crashed_still_removes_a_late_container(self):
        root = self._fake_docker(hang="run", engine="late", crash=True)
        preview = PreviewDeployment(self._snapshot(), _recipe())
        with self.assertRaisesRegex(PreviewError, "could not be started"), preview:
            self.fail("the preview must not start")
        self.assertEqual(preview.cleanup_status["status"], "removed")
        time.sleep(2.5)
        self.assertFalse((root / "container").exists())

    def test_command_started_while_ownership_is_lost_is_stopped_at_once(self):
        stop = threading.Event()
        token = STOP_REQUESTED.set(stop)
        self.addCleanup(STOP_REQUESTED.reset, token)
        real = subprocess.Popen
        started = []

        def popen(*args, **options):
            stop.set()  # The loss is noticed after the check and before the start.
            started.append(real(*args, **options))
            return started[-1]

        begin = time.monotonic()
        with patch("factory.preview.subprocess.Popen", side_effect=popen), self.assertRaises(
            PreviewStoppedError
        ) as caught:
            _bounded_process(["sleep", "20"], timeout=20)
        self.assertLess(time.monotonic() - begin, 8)
        self.assertTrue(caught.exception.started)
        self.assertIsNotNone(started[0].poll())

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_termination_signal_removes_the_container_before_factory_exits(self):
        recipe = _recipe(checks=_CHECK)
        code = (
            "import json, os, sys\n"
            "from unittest.mock import patch\n"
            "from factory import cli, preview\n"
            "environment = dict(os.environ, PATH=sys.argv[1] + os.pathsep + os.environ['PATH'])\n"
            "def work(*_args):\n"
            "    with preview.PreviewDeployment(sys.argv[2], json.loads(sys.argv[3])) as deployment:\n"
            "        deployment.run_checks()\n"
            "    print('continued')\n"
            "with patch('factory.preview._check_local_docker', return_value=('local', 'unix:///unused', environment)):\n"
            "    with patch('factory.cli._dispatch', work):\n"
            "        cli.main(['status', '--repo', '.', '--run', 'a' * 32])\n"
        )
        cases = [
            ("run", "created", signal.SIGTERM, True),
            ("run", "late", signal.SIGTERM, True),
            ("run", "never", signal.SIGTERM, False),
            ("health", "created", signal.SIGTERM, True),
            ("check", "created", signal.SIGHUP, True),
            ("stop", "created", signal.SIGTERM, True),  # during the regular cleanup
        ]
        self._terminate(code, recipe, cases)

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_termination_signal_removes_the_container_of_a_stage(self):
        # The stage has its own signal handlers, so that its attempt is saved.
        code = (
            "import json, os, sys\n"
            "from unittest.mock import patch\n"
            "from factory import preview\n"
            "import test_workflow\n"
            "environment = dict(os.environ, PATH=sys.argv[1] + os.pathsep + os.environ['PATH'])\n"
            "case = test_workflow.WorkflowTests('test_an_interrupt_without_a_block_leaves_the_next_review_free')\n"
            "case.setUp()\n"
            "factory = case.factory\n"
            "run = factory.new_run()\n"
            "def work(*_args, **_options):\n"
            "    with preview.PreviewDeployment(sys.argv[2], json.loads(sys.argv[3])) as deployment:\n"
            "        deployment.run_checks()\n"
            "    print('continued')\n"
            "try:\n"
            "    with patch('factory.preview._check_local_docker', return_value=('local', 'unix:///unused', environment)):\n"
            "        with patch.object(factory, '_produce', work):\n"
            "            factory.run_stage(run, 'analyze')\n"
            "except SystemExit as error:\n"
            "    print('attempt', factory.store.load(run)['stages']['analyze']['status'])\n"
            "    leftover = getattr(error, 'preview_leftover', None)\n"
            "    if leftover:\n"
            "        print(json.dumps({'preview_leftover': leftover}), file=sys.stderr)\n"
            "    raise\n"
            "finally:\n"
            "    case.doCleanups()\n"
        )
        for output in self._terminate(code, _recipe(checks=_CHECK), [
            ("run", "created", signal.SIGTERM, True),
            ("run", "never", signal.SIGTERM, False),
            ("check", "created", signal.SIGHUP, True),
            ("stop", "created", signal.SIGTERM, True),
        ]):
            self.assertIn("attempt interrupted", output)

    def _terminate(self, code, recipe, cases):
        """Signal Factory twice while its Docker command hangs, and return what each case printed."""
        outputs = []
        for hang, engine, number, confirmed in cases:
            with self.subTest(hang=hang, engine=engine):
                root = self._fake_docker(hang=hang, engine=engine)
                (root / "hold").touch()
                process = subprocess.Popen(
                    [sys.executable, "-c", code, str(root), str(self._snapshot()), json.dumps(recipe)],
                    env=dict(os.environ, PYTHONPATH=os.pathsep.join(
                        (str(Path(cli.__file__).parents[1]), str(Path(__file__).parent)))),
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                self.addCleanup(process.kill)
                deadline = time.monotonic() + 20
                while not (root / "hanging").exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                process.send_signal(number)
                begin = time.monotonic()
                # The fake ``stop`` does not return before the second signal is sent.
                cleaning = root / ("hanging" if hang == "stop" else "stopping")
                while not cleaning.exists() and time.monotonic() < begin + 15:
                    time.sleep(0.02)
                self.assertTrue(cleaning.exists())
                self.assertIsNone(process.poll())
                if hang == "stop":
                    time.sleep(0.4)  # Two pending signals of one kind would merge.
                process.send_signal(number)  # A second signal must not cut the cleanup short.
                (root / "hold").unlink()
                stdout, stderr = process.communicate(timeout=50)
                self.assertEqual(process.returncode, 128 + number, stderr)
                # The fake command hangs for 20 seconds, so it was stopped.
                self.assertLess(time.monotonic() - begin, 17)
                self.assertNotIn("continued", stdout)
                outputs.append(stdout)
                self.assertFalse((root / "container").exists())
                if confirmed:
                    self.assertNotIn("preview_leftover", stderr)
                else:
                    self.assertEqual(json.loads(stderr)["preview_leftover"]["status"], "unknown")
        return outputs

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_termination_or_interrupt_during_start_and_cleanup_is_reported(self):
        self._fake_docker(hang="none")
        recipe = _recipe(checks=_CHECK)

        def signalled(error=None):
            def act(*_args, **_options):
                os.kill(os.getpid(), signal.SIGTERM)
                if error is not None:
                    raise error
            return act

        # The start fails by itself when the signal arrives.
        preview = PreviewDeployment(self._snapshot(), recipe)
        with patch.object(preview, "_wait_healthy", signalled(PreviewError("unhealthy"))):
            with self.assertRaises(SystemExit) as caught, preview:
                self.fail("the preview must not start")
        self.assertEqual(caught.exception.code, 143)
        self.assertEqual(preview.cleanup_status["status"], "removed")

        # The signal arrives before the container is requested.
        preview = PreviewDeployment(self._snapshot(), recipe)
        with patch("factory.preview._validate_image_config", signalled()):
            with self.assertRaises(SystemExit) as caught, preview:
                self.fail("the preview must not start")
        self.assertEqual(preview.cleanup_status["status"], "not_started")
        self.assertFalse(hasattr(caught.exception, "preview_leftover"))

        # Ctrl-C cuts the cleanup short, alone or after a termination signal.
        for first, expected in ((None, KeyboardInterrupt), (signal.SIGTERM, SystemExit)):
            for starting in (True, False):
                with self.subTest(expected=expected, starting=starting):
                    preview = PreviewDeployment(self._snapshot(), recipe)
                    health = KeyboardInterrupt() if starting else None

                    def remove():
                        if first is not None:
                            os.kill(os.getpid(), first)
                        raise KeyboardInterrupt

                    with patch.object(preview, "_wait_healthy", side_effect=health), patch.object(
                        preview, "_remove_container", remove
                    ), self.assertRaises(expected) as caught, preview:
                        pass
                    self.assertEqual(
                        caught.exception.preview_leftover,
                        {"container": preview.container_name, "status": "unknown"},
                    )
                    self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)

        # Ctrl-C during the start, and Docker cannot confirm the removal.
        preview = PreviewDeployment(self._snapshot(), recipe)
        with patch.object(preview, "_wait_healthy", side_effect=KeyboardInterrupt), patch.object(
            preview, "_try_remove_container", lambda: preview.cleanup_status.update(status="failed")
        ), self.assertRaises(KeyboardInterrupt) as caught, preview:
            pass
        self.assertEqual(caught.exception.preview_leftover["status"], "failed")

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_termination_ends_a_served_preview(self):
        self._fake_docker(hang="none")

        class Thread:
            polls = 0

            def is_alive(self):
                self.polls += 1
                return self.polls < 5

            def join(self, timeout=None):
                os.kill(os.getpid(), signal.SIGTERM)

        thread = Thread()
        with self.assertRaises(SystemExit) as caught, PreviewDeployment(self._snapshot(), _recipe()) as preview:
            def start(_port):
                preview._proxy_thread = thread
                return "http://127.0.0.1:1/"

            with patch.object(preview, "start_proxy", start), patch("builtins.print"):
                preview.serve(ttl_seconds=60)
        self.assertEqual(caught.exception.code, 143)
        self.assertEqual(thread.polls, 2)
        self.assertEqual(preview.cleanup_status["status"], "removed")

    @unittest.skipIf(os.name == "nt", "POSIX signals")
    def test_termination_handlers_are_restored_and_a_host_handler_is_kept(self):
        self._fake_docker(hang="none")
        recipe = _recipe(checks=_CHECK)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
        with PreviewDeployment(self._snapshot(), recipe):
            self.assertIsNot(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
        # A signal between two commands ends the preview at its regular end.
        with self.assertRaises(SystemExit) as caught, PreviewDeployment(self._snapshot(), recipe) as preview:
            os.kill(os.getpid(), signal.SIGTERM)
        self.assertEqual(caught.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(preview.cleanup_status["status"], "removed")
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
        seen = []
        self.addCleanup(signal.signal, signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGTERM, lambda *_args: seen.append(1))
        with PreviewDeployment(self._snapshot(), recipe) as preview:
            os.kill(os.getpid(), signal.SIGTERM)
            self.assertTrue(preview.run_checks())
        self.assertEqual(seen, [1])

    def test_probes_end_by_themselves_inside_the_container(self):
        slow = (
            "import http.client, time\n"
            "class Slow:\n"
            "    def __init__(self, *_args, **_options): pass\n"
            "    def request(self, *_args, **_options): time.sleep(20)\n"
            "    def close(self): pass\n"
            "http.client.HTTPConnection = Slow\n"
        )
        for probe, args in ((_HEALTH_PROBE, ["1", "/", "1"]), (_PROXY_REQUEST, ["1", "GET", "/", "1"])):
            result = subprocess.run([sys.executable, "-I", "-c", slow + probe, *args], timeout=15, check=False)
            self.assertEqual(result.returncode, -signal.SIGALRM)
        # Factory passes the limit that it applies to the Docker CLI.
        preview = PreviewDeployment(self._snapshot(), _recipe())
        preview.container_id = "a" * 64
        answer = {"returncode": 0, "stdout": "200", "timed_out": False}
        with patch.object(preview, "_docker", return_value=answer) as docker:
            preview._wait_healthy()
            self.assertEqual(docker.call_args.args[-1], str(math.ceil(docker.call_args.kwargs["timeout"])))
            with self.assertRaises(PreviewError):
                preview._request_preview("GET", "/")
            self.assertEqual(float(docker.call_args.args[-1]), docker.call_args.kwargs["timeout"])

    def test_input_that_nobody_reads_does_not_delay_the_result(self):
        child = "import os,sys,time; os.setsid(); print(os.getpid(), flush=True); time.sleep(20)"
        parent = "import subprocess,sys; subprocess.Popen([sys.executable, '-c', sys.argv[1]])"
        blocked = threading.Event()

        class Stuck:
            # Stands for a pipe that is full while a leftover child holds its reading end.
            def write(self, _data):
                blocked.wait(20)

            def flush(self):
                pass

            def close(self):
                blocked.wait(20)

        real = subprocess.Popen

        def popen(*args, **options):
            process = real(*args, **options)
            process.stdin.close()
            process.stdin = Stuck()
            return process

        started = time.monotonic()
        with patch("factory.preview.subprocess.Popen", side_effect=popen):
            result = _bounded_process([sys.executable, "-c", parent, child], timeout=2, input_data=b"x")
        elapsed = time.monotonic() - started
        blocked.set()
        os.kill(int(result["stdout"]), signal.SIGKILL)
        self.assertLess(elapsed, 10)
        self.assertTrue(result["timed_out"])

    def test_lost_ownership_stops_the_preview_and_still_removes_its_container(self):
        checks = [
            {"id": f"check-{name}", "category": "static", "description": "slow", "argv": ["tool", name]}
            for name in ("first", "second")
        ]
        scenario = [dict(checks[0], argv=["python3", "-I", "/factory-holdout/a.py"], timeout_seconds=30)]
        holdout = Path(self.temporary.name) / "holdout"
        holdout.mkdir()
        (holdout / "a.py").write_text("pass\n", encoding="utf-8")
        snapshot = self._snapshot()
        for hang, action in (("run", "run_checks"), ("health", "run_checks"),
                             ("check", "run_checks"), ("check", "run_holdout_checks")):
            with self.subTest(hang=hang, action=action):
                root = self._fake_docker(hang=hang)
                stop = self._lose_ownership_when_hanging(root)
                try:
                    preview = PreviewDeployment(snapshot, _recipe(checks=checks), holdout_snapshot=holdout)
                    started = time.monotonic()
                    with self.assertRaisesRegex(PreviewError, "stopped because the stage lost"), preview as opened:
                        if action == "run_checks":
                            opened.run_checks()
                        else:
                            opened.run_holdout_checks(scenario)
                    self.assertLess(time.monotonic() - started, 15)
                    # Only the removal ignored the request; it is still in force.
                    self.assertIs(STOP_REQUESTED.get(), stop)
                    with self.assertRaisesRegex(PreviewError, "not started"):
                        _bounded_process(["true"], timeout=1)
                finally:
                    STOP_REQUESTED.set(None)
                log = (root / "log").read_text(encoding="utf-8").splitlines()
                removal = ["stop", "rm", "ps"] if hang == "run" else ["stop", "rm", "ps", "ps"]
                self.assertEqual([line.split()[0] for line in log[-len(removal):]], removal)
                self.assertEqual(sum(line.startswith("check ") for line in log), hang == "check")
                self.assertFalse((root / "container").exists())
                self.assertEqual(preview.cleanup_status["status"], "removed")
                shutil.rmtree(root)

    def test_removal_is_not_confirmed_by_an_incomplete_listing(self):
        done = {"returncode": 0, "stdout": "", "timed_out": False, "stdout_truncated": False}
        for change, expected in (({}, "removed"), ({"timed_out": True}, "unknown"),
                                 ({"stdout_truncated": True, "stdout": "other\n"}, "unknown"),
                                 ({"returncode": 1}, "unknown")):
            with self.subTest(change=change):
                preview = PreviewDeployment.__new__(PreviewDeployment)
                preview.container_id, preview.container_name = "a" * 64, "dark-factory-preview-x"
                with patch.object(preview, "_docker", side_effect=[done, done, dict(done, **change), done]):
                    preview._remove_container()
                self.assertEqual(preview.cleanup_status["status"], expected)

    def test_auto_removal_polls_only_the_owned_id_then_checks_the_name(self):
        deployment = PreviewDeployment(self._snapshot(), _recipe())
        owned = deployment.container_id = "a" * 64
        name = deployment.container_name
        present = f"{owned} {name}\n"
        now = 0.0
        budgets = []

        def sleep(seconds):
            nonlocal now
            now += seconds

        def docker(*args, timeout):
            if args[0] in ("stop", "rm"):
                self.assertEqual(args[-1], owned)
                return {"returncode": int(args[0] == "rm"), "stdout": owned if args[0] == "stop" else ""}
            self.assertEqual(args[:4], ("ps", "--all", "--no-trunc", "--filter"))
            self.assertEqual(args[5], "--format")
            budgets.append(timeout)
            if args[4] == f"id={owned}":
                self.assertEqual(args[6], "{{.ID}} {{.Names}}")
                output = present if now < 0.35 else ""
            else:
                self.assertEqual(args[4:], (f"name={name}", "--format", "{{.Names}}"))
                self.assertGreaterEqual(now, 0.35)
                output = ""
            return {"returncode": 0, "stdout": output, "timed_out": False, "stdout_truncated": False}

        with (
            patch.object(deployment, "_docker", side_effect=docker) as commands,
            patch("factory.preview.time.monotonic", side_effect=lambda: now),
            patch("factory.preview.time.sleep", side_effect=sleep),
        ):
            deployment._remove_container()
        self.assertEqual([call.args[0] for call in commands.call_args_list], ["stop", "rm", "ps", "ps", "ps", "ps"])
        self.assertTrue(0 < budgets[-1] < budgets[0] <= 8.0)
        self.assertEqual(deployment.cleanup_status, {"status": "removed", "stop_exit_code": 0, "remove_exit_code": 1})
        self.assertIsNone(deployment.container_id)

    def test_removal_does_not_follow_changed_identity_or_accept_an_uncertain_listing(self):
        owned, name = "a" * 64, "dark-factory-preview-x"
        empty = {"returncode": 0, "stdout": "", "timed_out": False, "stdout_truncated": False}
        present = dict(empty, stdout=f"{owned} {name}\n")
        for scenario, listings, expected in (
            ("renamed", [dict(empty, stdout=f"{owned} renamed\n")], "failed"),
            ("replaced", [empty, dict(empty, stdout=f"{name}\n")], "failed"),
            ("changed ID", [dict(empty, stdout=f"{'b' * 64} {name}\n")], "failed"),
            ("no response", [present, PreviewError("unavailable")], "unknown"),
            ("partial", [present, dict(empty, stdout_truncated=True)], "unknown"),
            ("timeout", [present, dict(empty, timed_out=True)], "unknown"),
            ("nonzero", [present, dict(empty, returncode=1)], "unknown"),
            ("missing name check", [empty, dict(empty, returncode=1)], "unknown"),
            ("malformed", [empty, dict(empty, stdout="unexpected\n")], "unknown"),
            ("persistent", [present] * 3, "failed"),
            ("late", [empty, empty], "unknown"),
        ):
            with self.subTest(scenario=scenario):
                deployment = PreviewDeployment(self._snapshot(), _recipe())
                deployment.container_id, deployment.container_name = owned, name
                now = 0.0
                responses = iter([empty, empty, *listings])

                def sleep(seconds):
                    nonlocal now
                    now += seconds

                def docker(*args, timeout):
                    if scenario == "late" and f"name={name}" in args:
                        sleep(timeout)
                    result = next(responses)
                    if isinstance(result, Exception):
                        raise result
                    return result

                with (
                    patch.object(deployment, "_docker", side_effect=docker) as commands,
                    patch("factory.preview.time.monotonic", side_effect=lambda: now),
                    patch("factory.preview.time.sleep", side_effect=sleep),
                    patch("factory.preview._REMOVE_SETTLE_SECONDS", 0.5),
                ):
                    deployment._remove_container()
                self.assertEqual(deployment.cleanup_status["status"], expected)
                self.assertEqual(deployment.container_id, owned)
                self.assertEqual([call.args[0] for call in commands.call_args_list], ["stop", "rm"] + ["ps"] * len(listings))
                self.assertLessEqual(now, 0.5)

    def test_check_evidence_omits_untrusted_output_and_failure_is_not_passed(self):
        recipe = _recipe(
            checks=[
                {"id": "failed-check", "category": "static", "description": "must fail", "argv": ["false"]},
                {"id": "timed-check", "category": "red_team", "description": "must time out", "argv": ["sleep", "3"]},
            ]
        )
        preview = PreviewDeployment.__new__(PreviewDeployment)
        preview.recipe = normalize_recipe(recipe)
        preview.container_id = "a" * 64
        preview._closed = False
        failures = [
            {"returncode": 1, "timed_out": False, "stdout": "Authorization: Negotiate negotiate-secret-value", "stderr": "Cookie: session=session-secret-value", "stdout_bytes": 45, "stderr_bytes": 37, "stdout_truncated": False, "stderr_truncated": False, "duration_seconds": 0.01},
            {"returncode": -9, "timed_out": True, "stdout": "Authorization: OAuth oauth-secret-value", "stderr": "Set-Cookie: auth=cookie-secret-value", "stdout_bytes": 38, "stderr_bytes": 37, "stdout_truncated": False, "stderr_truncated": False, "duration_seconds": 0.1},
        ]
        with patch.object(preview, "_docker", side_effect=failures) as docker:
            result = preview.run_checks()
        self.assertEqual([item["passed"] for item in result], [False, False])
        self.assertEqual([item["argv"] for item in result], [check["argv"] for check in recipe["checks"]])
        self.assertEqual([item["category"] for item in result], ["static", "red_team"])
        serialized = json.dumps(result)
        for secret in (
            "negotiate-secret-value",
            "session-secret-value",
            "oauth-secret-value",
            "cookie-secret-value",
        ):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, serialized)
        for item in result:
            self.assertNotIn("stdout", item)
            self.assertNotIn("stderr", item)
        self.assertEqual(docker.call_count, 2)

    def test_cleanup_failure_is_reported_and_can_be_retried(self):
        preview = PreviewDeployment.__new__(PreviewDeployment)
        preview._closed = False
        preview._start_attempted = True
        preview.context = "default"
        preview._docker_host = "unix:///tmp/fake-docker.sock"
        preview._environment = {}
        preview.container_name = "dark-factory-preview-" + "a" * 32
        preview.container_id = None
        preview._proxy = None
        preview._proxy_thread = None

        still_present = [
            {"returncode": 0, "stdout": "", "timed_out": False},
            {"returncode": 0, "stdout": "", "timed_out": False},
            {"returncode": 0, "stdout": preview.container_name + "\n", "timed_out": False},
        ]
        with patch.object(preview, "_docker", side_effect=still_present):
            with self.assertRaisesRegex(PreviewError, "cleanup could not be confirmed"):
                preview.close()
        self.assertEqual(preview.cleanup_status["status"], "failed")

        absent = [
            {"returncode": 1, "stdout": "", "timed_out": False},
            {"returncode": 0, "stdout": "", "timed_out": False},
            {"returncode": 0, "stdout": "", "timed_out": False},
        ]
        with patch.object(preview, "_docker", side_effect=absent):
            preview.close()
        self.assertEqual(preview.cleanup_status["status"], "removed")


class PreviewStartContainerArgvTests(unittest.TestCase):
    def _start(self, *, run_id, expires_at):
        preview = PreviewDeployment.__new__(PreviewDeployment)
        preview.snapshot = "/dark-factory-preview-snapshot"
        preview.holdout_snapshot = None
        preview.run_id = run_id
        preview.expires_at = expires_at
        preview._start_attempted = False
        preview.container_id = None
        preview.image_id = "sha256:" + "a" * 64
        preview.container_name = "dark-factory-preview-fixture"
        preview.recipe = {"argv": ["python3", "-I", "/workspace/server.py"]}
        return preview

    def _expected(self, *, labels):
        return [
            "run",
            "--detach",
            "--rm",
            "--pull=never",
            "--name=dark-factory-preview-fixture",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--user=65534:65534",
            "--memory=512m",
            "--memory-swap=512m",
            "--cpus=1",
            "--pids-limit=64",
            "--ulimit=nofile=256:256",
            "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777",
            "--log-driver=none",
            "--workdir=/workspace",
            "--mount",
            "type=bind,src=/dark-factory-preview-snapshot,dst=/workspace,readonly,bind-propagation=rprivate",
            "--env=HOME=/tmp",
            "--env=PYTHONDONTWRITEBYTECODE=1",
            "--entrypoint=python3",
            *labels,
            "sha256:" + "a" * 64,
            "-I",
            "/workspace/server.py",
        ]

    def test_owner_and_expiry_labels_precede_image_and_command(self):
        preview = self._start(run_id="1" * 32, expires_at=1_800_000_000)
        with patch.object(
            preview,
            "_docker",
            return_value={"stdout": "b" * 64, "timed_out": False, "returncode": 0},
        ) as docker:
            preview._start_container()
        docker.assert_called_once_with(
            *self._expected(
                labels=[
                    "--label",
                    "dark-factory.run_id=" + "1" * 32,
                    "--label",
                    "dark-factory.expires_at=1800000000",
                ]
            ),
            timeout=60.0,
        )
        self.assertEqual(preview.container_id, "b" * 64)

    def test_unowned_preview_keeps_exact_no_label_argv(self):
        preview = self._start(run_id=None, expires_at=1_800_000_000)
        with patch.object(
            preview,
            "_docker",
            return_value={"stdout": "b" * 64, "timed_out": False, "returncode": 0},
        ) as docker:
            preview._start_container()
        docker.assert_called_once_with(*self._expected(labels=[]), timeout=60.0)

    def test_owner_label_without_expiry_keeps_incomplete_label_branch(self):
        preview = self._start(run_id="1" * 32, expires_at=None)
        with patch.object(
            preview,
            "_docker",
            return_value={"stdout": "b" * 64, "timed_out": False, "returncode": 0},
        ) as docker:
            preview._start_container()
        docker.assert_called_once_with(
            *self._expected(labels=["--label", "dark-factory.run_id=" + "1" * 32]),
            timeout=60.0,
        )


@unittest.skipUnless(os.environ.get("FACTORY_TEST_DOCKER") == "1", "set FACTORY_TEST_DOCKER=1 for the local Docker integration check")
class DockerPreviewIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.snapshot = Path(self.temporary.name) / "snapshot"
        self.snapshot.mkdir(mode=0o755)
        (self.snapshot / "index.html").write_text("<h1>local preview fixture</h1>", encoding="utf-8")
        (self.snapshot / "server.py").write_text(
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "class Handler(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        if self.path == '/redirect':\n"
            "            self.send_response(302)\n"
            "            self.send_header('Location', 'https://example.invalid/outside')\n"
            "            self.send_header('Set-Cookie', 'preview=synthetic')\n"
            "            self.end_headers()\n"
            "            return\n"
            "        body = b'<h1>local preview fixture</h1>'\n"
            "        self.send_response(200)\n"
            "        self.send_header('Content-Type', 'text/html; charset=utf-8')\n"
            "        self.send_header('Set-Cookie', 'preview=synthetic')\n"
            "        self.send_header('Content-Length', str(len(body)))\n"
            "        self.end_headers()\n"
            "        self.wfile.write(body)\n"
            "    def log_message(self, format, *args):\n"
            "        pass\n"
            "HTTPServer(('127.0.0.1', 8765), Handler).serve_forever()\n",
            encoding="utf-8",
        )

    def _recipe(self):
        recipe = _recipe(
            checks=[
                {
                    "id": "static-index",
                    "category": "static",
                    "description": "Check the exact exported fixture file.",
                    "argv": ["python3", "-I", "-c", "from pathlib import Path; assert 'local preview fixture' in Path('/workspace/index.html').read_text()"],
                },
                {
                    "id": "acceptance-readonly",
                    "category": "acceptance",
                    "description": "Confirm the mounted snapshot is read-only.",
                    "argv": ["python3", "-I", "-c", "exec(\"from pathlib import Path\\np=Path('/workspace/blocked-write')\\ntry:\\n p.write_text('x')\\nexcept OSError:\\n pass\\nelse:\\n raise SystemExit(1)\")"],
                },
                {
                    "id": "red-team-egress",
                    "category": "red_team",
                    "description": "Confirm an external TCP connection cannot leave the preview network.",
                    "argv": ["python3", "-I", "-c", "exec(\"import socket\\ns=socket.socket()\\ns.settimeout(0.5)\\ntry:\\n s.connect(('203.0.113.1', 80))\\nexcept OSError:\\n pass\\nelse:\\n raise SystemExit(1)\\nfinally:\\n s.close()\")"],
                },
                {
                    "id": "host-environment",
                    "category": "red_team",
                    "description": "Confirm host environment values are not passed into the container.",
                    "argv": ["python3", "-I", "-c", "import os; assert 'DARK_FACTORY_HOST_MARKER' not in os.environ"],
                },
            ]
        )
        recipe["argv"] = ["python3", "-I", "/workspace/server.py"]
        return recipe

    def test_local_preview_health_checks_proxy_and_cleanup(self):
        with patch.dict(os.environ, {"DARK_FACTORY_HOST_MARKER": "must-not-enter-container"}):
            preview = deployment(self.snapshot, self._recipe())
            with preview as environment:
                self.assertEqual(environment.health["status"], "healthy")
                self.assertRegex(environment.health["image_id"], _IMAGE_ID_RE)
                self.assertEqual(environment.health["http_status"], 200)
                host_config_result = environment._docker(
                    "inspect", "--format", "{{json .HostConfig}}", environment.container_id
                )
                config_result = environment._docker(
                    "inspect", "--format", "{{json .Config}}", environment.container_id
                )
                mounts_result = environment._docker(
                    "inspect", "--format", "{{json .Mounts}}", environment.container_id
                )
                self.assertEqual(host_config_result["returncode"], 0)
                self.assertEqual(config_result["returncode"], 0)
                self.assertEqual(mounts_result["returncode"], 0)
                host_config = json.loads(host_config_result["stdout"])
                container_config = json.loads(config_result["stdout"])
                mounts = json.loads(mounts_result["stdout"])
                self.assertEqual(host_config["NetworkMode"], "none")
                self.assertTrue(host_config["ReadonlyRootfs"])
                self.assertEqual(host_config["CapDrop"], ["ALL"])
                self.assertIn("no-new-privileges:true", host_config["SecurityOpt"])
                self.assertEqual(host_config["PidsLimit"], 64)
                self.assertEqual(host_config["Memory"], 512 * 1024 * 1024)
                self.assertEqual(host_config["MemorySwap"], 512 * 1024 * 1024)
                self.assertEqual(host_config["NanoCpus"], 1_000_000_000)
                self.assertFalse(host_config["Privileged"])
                self.assertFalse(host_config["PublishAllPorts"])
                self.assertFalse(host_config["PortBindings"])
                self.assertEqual(container_config["User"], "65534:65534")
                self.assertEqual(container_config["Image"], environment.health["image_id"])
                self.assertFalse(any("DARK_FACTORY_HOST_MARKER" in item for item in container_config["Env"]))
                self.assertEqual(environment.health["docker_context"], environment.context)
                self.assertTrue(environment._docker_host.startswith("unix:///"))
                workspace_mount = next(item for item in mounts if item["Destination"] == "/workspace")
                self.assertEqual(workspace_mount["Source"], str(self.snapshot.resolve()))
                self.assertFalse(workspace_mount["RW"])
                self.assertEqual({item["Destination"] for item in mounts} - {"/workspace", "/tmp"}, set())
                self.assertEqual([item for item in mounts if item["Type"] == "bind"], [workspace_mount])
                results = environment.run_checks()
                self.assertTrue(all(item["passed"] for item in results), results)
                self.assertEqual({item["category"] for item in results}, {"static", "acceptance", "red_team"})

                url = environment.start_proxy()
                parsed = urlsplit(url)
                self.assertEqual(parsed.hostname, "127.0.0.1")
                self.assertEqual(environment._proxy.server_address[0], "127.0.0.1")
                connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
                connection.request("GET", "/")
                response = connection.getresponse()
                body = response.read()
                self.assertEqual(response.status, 200)
                self.assertIn(b"local preview fixture", body)
                policy = response.getheader("Content-Security-Policy")
                self.assertIn("connect-src 'self'", policy)
                self.assertNotIn("https:", policy)
                self.assertIsNone(response.getheader("Location"))
                self.assertIsNone(response.getheader("Set-Cookie"))
                connection.close()

                redirect = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
                redirect.request("GET", "/redirect")
                redirect_response = redirect.getresponse()
                self.assertEqual(redirect_response.status, 502)
                redirect_response.read()
                self.assertIsNone(redirect_response.getheader("Location"))
                self.assertIsNone(redirect_response.getheader("Set-Cookie"))
                redirect.close()

                wrong_host = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
                wrong_host.request("GET", "/", headers={"Host": "attacker.invalid"})
                wrong_response = wrong_host.getresponse()
                self.assertEqual(wrong_response.status, 400)
                wrong_response.read()
                wrong_host.close()

                duplicate_host = socket.create_connection((parsed.hostname, parsed.port), timeout=5)
                duplicate_host.sendall(
                    (
                        f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{parsed.port}\r\n"
                        "Host: attacker.invalid\r\nConnection: close\r\n\r\n"
                    ).encode("ascii")
                )
                self.assertTrue(duplicate_host.recv(4096).startswith(b"HTTP/1.1 400"))
                duplicate_host.close()
                self.assertEqual(environment.cleanup_status["status"], "not_started")
                self.container_name = environment.container_name
        self.assertEqual(preview.cleanup_status["status"], "removed")
        leftovers = preview._docker(
            "ps", "--all", "--filter", f"name={self.container_name}", "--format", "{{.Names}}", timeout=8.0
        )
        self.assertEqual(leftovers["returncode"], 0)
        remaining_names = {line.strip().removeprefix("/") for line in leftovers["stdout"].splitlines()}
        self.assertNotIn(self.container_name, remaining_names)

    def test_failed_startup_is_removed(self):
        recipe = self._recipe()
        recipe["argv"] = ["python3", "-I", "-c", "raise SystemExit(7)"]
        with patch("factory.preview.HEALTH_TIMEOUT", 2.0):
            preview = deployment(self.snapshot, recipe)
            with self.assertRaisesRegex(PreviewError, "health check"):
                preview.__enter__()
        self.assertEqual(preview.cleanup_status["status"], "removed")


@unittest.skipUnless(os.environ.get("FACTORY_TEST_DOCKER") == "1", "set FACTORY_TEST_DOCKER=1 for the local Docker owner-label integration check")
class DockerPreviewOwnerLabelIntegrationTests(unittest.TestCase):
    def test_local_preview_inspects_owner_labels_command_health_and_cleanup(self):
        with tempfile.TemporaryDirectory() as temporary:
            snapshot = Path(temporary) / "snapshot"
            snapshot.mkdir(mode=0o755)
            (snapshot / "server.py").write_text(
                "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
                "class Handler(BaseHTTPRequestHandler):\n"
                "    def do_GET(self):\n"
                "        self.send_response(204)\n"
                "        self.end_headers()\n"
                "    def log_message(self, format, *args):\n"
                "        pass\n"
                "HTTPServer(('127.0.0.1', 8765), Handler).serve_forever()\n",
                encoding="utf-8",
            )
            recipe = {
                "version": 1,
                "image": "python:3.12-slim",
                "argv": ["python3", "-I", "/workspace/server.py"],
                "port": 8765,
                "health_path": "/",
                "checks": [],
            }
            preview = PreviewDeployment(
                snapshot,
                recipe,
                run_id="1" * 32,
                ttl_seconds=3600,
            )
            container_name = preview.container_name
            with preview as environment:
                self.assertEqual(environment.health["status"], "healthy")
                self.assertEqual(environment.health["http_status"], 204)
                config_result = environment._docker(
                    "inspect", "--format", "{{json .Config}}", environment.container_id
                )
                self.assertEqual(config_result["returncode"], 0, config_result)
                config = json.loads(config_result["stdout"])
                self.assertEqual(
                    config["Labels"]["dark-factory.run_id"], "1" * 32
                )
                self.assertEqual(
                    config["Labels"]["dark-factory.expires_at"],
                    str(environment.expires_at),
                )
                self.assertEqual(config["Cmd"], ["-I", "/workspace/server.py"])
            self.assertEqual(preview.cleanup_status["status"], "removed")
            remaining = preview._docker(
                "ps",
                "--all",
                "--filter",
                f"name={container_name}",
                "--format",
                "{{.Names}}",
                timeout=8.0,
            )
            self.assertEqual(remaining["returncode"], 0, remaining)
            names = {line.strip().removeprefix("/") for line in remaining["stdout"].splitlines()}
            self.assertNotIn(container_name, names)


if __name__ == "__main__":
    unittest.main()
