import argparse
import io
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import contextlib
from pathlib import Path
from unittest.mock import patch

from factory import agents, cli, codekb_draft, issue_intake, queue_dispatch, workflow
from factory.agents import AgentError, ClaudeAgents, CodexAgents
from factory.sources import Repository
from factory.state import Store
from factory.workflow import Factory


_OPTION_ID_PATTERN = r"^[a-z][a-z0-9_-]{0,15}$"


def event_stream(*events):
    return b"".join(
        json.dumps(event, separators=(",", ":")).encode("utf-8") + b"\n"
        for event in events
    )


def good_events(session="session-123"):
    return event_stream(
        {"type": "thread.started", "thread_id": session},
        {"type": "turn.started", "turn_id": "turn-1"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
        {"type": "turn.completed", "turn_id": "turn-1"},
    )


def _assert_strict_provider_schema(testcase, schema, path="root"):
    if schema.get("type") == "object" or "properties" in schema:
        properties = schema.get("properties")
        required = schema.get("required")
        testcase.assertEqual(schema.get("type"), "object", path)
        testcase.assertIsInstance(properties, dict, path)
        testcase.assertIsInstance(required, list, path)
        testcase.assertEqual(len(required), len(set(required)), path)
        testcase.assertEqual(set(required), set(properties), path)
        testcase.assertIs(schema.get("additionalProperties"), False, path)
    for key, child in schema.get("properties", {}).items():
        _assert_strict_provider_schema(testcase, child, f"{path}.properties.{key}")
    if "items" in schema:
        _assert_strict_provider_schema(testcase, schema["items"], f"{path}.items")
    if isinstance(schema.get("additionalProperties"), dict):
        _assert_strict_provider_schema(
            testcase, schema["additionalProperties"], f"{path}.additionalProperties"
        )
    for index, child in enumerate(schema.get("anyOf", [])):
        _assert_strict_provider_schema(testcase, child, f"{path}.anyOf[{index}]")


class _CaptureStdin(io.BytesIO):
    def close(self):
        self.was_closed = True


class _FakeProcess:
    # Above every platform's PID range, so a group signal can never hit a process.
    pid = 2**31 - 1

    def __init__(
        self,
        argv,
        *,
        cwd,
        stdout=None,
        stderr=b"",
        response=b'{"answer":"ok"}',
        returncode=0,
        write_response=True,
        timeout=False,
    ):
        self.argv = argv
        self.cwd = Path(cwd)
        self.stdin = _CaptureStdin()
        self.stdout = io.BytesIO(good_events() if stdout is None else stdout)
        self.stderr = io.BytesIO(stderr)
        self.returncode = returncode
        self.timeout = timeout
        self.wait_calls = 0
        self.wait_timeouts = []
        self.killed = False
        schema_path = Path(argv[argv.index("--output-schema") + 1])
        self.schema_bytes = schema_path.read_bytes()
        if write_response:
            output_path = Path(argv[argv.index("-o") + 1])
            output_path.write_bytes(response)

    def wait(self, timeout=None):
        self.wait_calls += 1
        self.wait_timeouts.append(timeout)
        if self.timeout and self.wait_calls == 1:
            raise subprocess.TimeoutExpired("codex", timeout)
        return self.returncode

    def kill(self):
        self.killed = True


@unittest.skipUnless(hasattr(os, "killpg"), "POSIX process groups are required")
class ModelProcessStopTests(unittest.TestCase):
    """A stopped model call must not leave the CLI or its children running."""

    # The parent starts a child that holds no pipes, reports both PIDs, then hangs.
    script = (
        "import os, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
        " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "temporary = sys.argv[1] + '.tmp'\n"
        "open(temporary, 'w').write(f'{os.getpid()} {child.pid}')\n"
        "os.replace(temporary, sys.argv[1])\n"
        "time.sleep(60)\n"
    )

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.pids_path = Path(self.temporary.name) / "pids"

    def pids(self):
        deadline = time.monotonic() + 10
        while not self.pids_path.exists():
            self.assertLess(time.monotonic(), deadline, "synthetic worker did not start")
            time.sleep(0.01)
        return [int(value) for value in self.pids_path.read_text().split()]

    def assert_stopped(self, pids):
        deadline = time.monotonic() + 5
        for pid in pids:
            while True:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                try:
                    # Linux keeps an ended child listed until its new parent collects it.
                    if ") Z " in Path(f"/proc/{pid}/stat").read_text(encoding="utf-8"):
                        break
                except OSError:
                    pass
                self.assertLess(time.monotonic(), deadline, f"process {pid} is still running")
                time.sleep(0.02)

    def run_worker(self, timeout_seconds):
        return agents._run_bounded(
            [sys.executable, "-c", self.script, str(self.pids_path)],
            cwd=Path(self.temporary.name),
            environment=os.environ.copy(),
            request=b"",
            timeout_seconds=timeout_seconds,
        )

    def test_timeout_stops_the_cli_and_its_children(self):
        with self.assertRaises(agents.AgentTimeoutError):
            self.run_worker(2)
        self.assert_stopped(self.pids())

    def test_timeout_still_applies_while_ownership_is_watched(self):
        token = agents.STOP_REQUESTED.set(threading.Event())
        self.addCleanup(agents.STOP_REQUESTED.reset, token)
        with self.assertRaises(agents.AgentTimeoutError):
            self.run_worker(2)
        self.assert_stopped(self.pids())

    def test_termination_signal_stops_the_cli_and_restores_the_handler(self):
        def terminate():
            self.pids()
            os.kill(os.getpid(), signal.SIGTERM)

        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
        sender = threading.Thread(target=terminate)
        sender.start()
        with self.assertRaises(SystemExit) as stopped:
            self.run_worker(30)
        sender.join(5)
        self.assertEqual(stopped.exception.code, 128 + signal.SIGTERM)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
        self.assert_stopped(self.pids())

    def test_termination_while_starting_or_joining_threads_stops_the_cli(self):
        real = {"start": threading.Thread.start, "join": threading.Thread.join}
        cases = [("start", signal.SIGTERM), ("start", signal.SIGHUP), ("join", signal.SIGTERM)]
        for method, number in cases:
            # The test run itself may ignore a signal, for example under nohup.
            self.addCleanup(signal.signal, number, signal.getsignal(number))
            signal.signal(number, signal.SIG_DFL)
            with self.subTest(method=method, signal=number):
                self.pids_path.unlink(missing_ok=True)
                sent = []

                def interrupted(thread, *args, **kwargs):
                    if not sent:
                        sent.append(self.pids())
                        os.kill(os.getpid(), number)
                    return real[method](thread, *args, **kwargs)

                def wait(process, timeout=None):
                    # Let the joining case pass the leader's own wait.
                    return 0 if method == "join" and not sent else real_wait(process, timeout)

                real_wait = subprocess.Popen.wait
                with (
                    patch.object(threading.Thread, method, interrupted),
                    patch.object(subprocess.Popen, "wait", wait),
                    self.assertRaises(SystemExit) as stopped,
                ):
                    self.run_worker(30)
                self.assertEqual(stopped.exception.code, 128 + number)
                self.assertIs(signal.getsignal(number), signal.SIG_DFL)
                self.assert_stopped(sent[0])

    def test_interrupt_right_after_the_cli_starts_stops_it(self):
        real_popen = subprocess.Popen
        for number, expected in ((signal.SIGINT, KeyboardInterrupt), (signal.SIGTERM, SystemExit)):
            handler = signal.default_int_handler if number == signal.SIGINT else signal.SIG_DFL
            self.addCleanup(signal.signal, number, signal.getsignal(number))
            signal.signal(number, handler)
            with self.subTest(signal=number):
                self.pids_path.unlink(missing_ok=True)
                started = []

                def popen(*args, **kwargs):
                    process = real_popen(*args, **kwargs)
                    started.append(process)
                    self.pids()
                    # The caller has no reference to the process yet.
                    os.kill(os.getpid(), number)
                    return process

                with patch.object(subprocess, "Popen", popen), self.assertRaises(expected):
                    self.run_worker(30)
                streams = (started[0].stdin, started[0].stdout, started[0].stderr)
                try:
                    self.assertTrue(all(stream.closed for stream in streams))
                finally:
                    for stream in streams:
                        if not stream.closed:
                            stream.close()
                self.assertIs(signal.getsignal(number), handler)
                self.assert_stopped(self.pids())

    def test_thread_start_failure_closes_only_unclaimed_pipes(self):
        real_popen = subprocess.Popen
        real_start = threading.Thread.start

        class ObservedPipe:
            def __init__(self, pipe):
                self.pipe = pipe
                self.closed_by = []

            def __getattr__(self, name):
                return getattr(self.pipe, name)

            def close(self):
                self.closed_by.append(threading.current_thread())
                self.pipe.close()

        for index in range(3):
            for after_start in (False, True):
                with self.subTest(index=index, after_start=after_start):
                    processes = []
                    started_threads = []
                    calls = 0

                    def popen(*args, **kwargs):
                        process = real_popen(*args, **kwargs)
                        for name in ("stdin", "stdout", "stderr"):
                            setattr(process, name, ObservedPipe(getattr(process, name)))
                        processes.append(process)
                        return process

                    def start(thread):
                        nonlocal calls
                        current = calls
                        calls += 1
                        if current == index and not after_start:
                            raise RuntimeError("synthetic start failure")
                        real_start(thread)
                        started_threads.append(thread)
                        if current == index:
                            raise RuntimeError("synthetic start failure")

                    try:
                        with (
                            patch.object(subprocess, "Popen", popen),
                            patch.object(threading.Thread, "start", start),
                            self.assertRaisesRegex(RuntimeError, "synthetic start failure"),
                        ):
                            agents._run_bounded(
                                [sys.executable, "-c", "import time; time.sleep(60)"],
                                cwd=Path(self.temporary.name), environment=os.environ.copy(),
                                request=b"", timeout_seconds=10,
                            )
                        self.assertIsNotNone(processes[0].poll())
                        for thread in started_threads:
                            thread.join(timeout=5)
                            self.assertFalse(thread.is_alive())
                        streams = (processes[0].stdin, processes[0].stdout, processes[0].stderr)
                        self.assertTrue(all(stream.closed for stream in streams))
                        for stream in streams:
                            owner = threading.current_thread()
                            for thread, candidate in zip(
                                started_threads, (streams[1], streams[2], streams[0])
                            ):
                                if stream is candidate:
                                    owner = thread
                            self.assertEqual(stream.closed_by, [owner])
                    finally:
                        for process in processes:
                            for stream in (process.stdin, process.stdout, process.stderr):
                                if not stream.closed:
                                    stream.close()

    def test_child_that_keeps_the_pipes_open_is_stopped(self):
        script = (
            "import os, subprocess, sys\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "open(sys.argv[1], 'w').write(str(child.pid))\n"
        )
        with self.assertRaisesRegex(agents.AgentError, "could not be read safely"):
            agents._run_bounded(
                [sys.executable, "-c", script, str(self.pids_path)],
                cwd=Path(self.temporary.name), environment=os.environ.copy(),
                request=b"", timeout_seconds=30,
            )
        self.assert_stopped(self.pids())

    def test_a_process_outside_the_group_that_keeps_the_pipe_does_not_hold_the_call(self):
        script = (
            "import os, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
            "open(sys.argv[1], 'w').write(str(child.pid))\n"
            "print('received', flush=True)\n"
            "time.sleep(60)\n"
        )
        started = time.monotonic()
        try:
            with self.assertRaises(agents.AgentTimeoutError) as caught:
                agents._run_bounded(
                    [sys.executable, "-c", script, str(self.pids_path)],
                    cwd=Path(self.temporary.name), environment=os.environ.copy(),
                    request=b"", timeout_seconds=3,
                )
            self.assertLess(time.monotonic() - started, 20)
            self.assertEqual((caught.exception.received, caught.exception.unread_output), (b"received\n", True))
        finally:
            for pid in self.pids():
                os.kill(pid, signal.SIGKILL)

    def _failed_output(self, script, popen=subprocess.Popen, **options):
        with patch.object(agents.subprocess, "Popen", popen), self.assertRaises(agents.AgentError) as caught:
            agents._run_bounded(
                [sys.executable, "-c", script], cwd=Path(self.temporary.name), environment=os.environ.copy(),
                request=b"", timeout_seconds=30, **options)
        return caught.exception

    def test_output_that_was_cut_or_not_readable_is_unread(self):
        class Unreadable:
            def __init__(self, stream):
                self.close = stream.close

            def read(self, _size):
                raise OSError("fixed")

            read1 = read

        real_popen = subprocess.Popen

        def unreadable(name):
            def popen(*arguments, **options):
                process = real_popen(*arguments, **options)
                setattr(process, name, Unreadable(getattr(process, name)))
                return process
            return popen

        with patch.object(agents, "MAX_STDERR_BYTES", 5):
            for name, script, options, unread in (
                ("stdout past the limit", "print('x' * 100)", {"stdout_limit": 20}, True),
                ("stderr past the limit", "import sys; sys.stderr.write('x' * 100)", {}, False),
                ("stdout not readable", "pass", {"popen": unreadable("stdout")}, True),
                ("stderr not readable", "pass", {"popen": unreadable("stderr")}, False),
            ):
                with self.subTest(name):
                    self.assertIs(self._failed_output(script, **options).unread_output, unread)

    def test_keyboard_interrupt_stops_the_cli_and_its_children(self):
        real_wait = subprocess.Popen.wait
        interrupted = []

        def wait(process, timeout=None):
            if not interrupted and timeout == 30:
                self.pids()
                interrupted.append(True)
                raise KeyboardInterrupt
            return real_wait(process, timeout)

        with patch.object(subprocess.Popen, "wait", wait), self.assertRaises(KeyboardInterrupt):
            self.run_worker(30)
        self.assert_stopped(self.pids())


class CodexAgentsTests(unittest.TestCase):
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
        "additionalProperties": False,
    }

    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.codex_path = Path(self.home.name) / "bin" / "codex"
        self.codex_path.parent.mkdir()
        self.codex_path.write_text("#!/bin/sh\nexit 0\n")
        self.codex_path.chmod(0o700)
        self.env_patch = patch.dict(
            os.environ,
            {
                "PATH": "/opt/codex/bin:/usr/bin",
                "HOME": self.home.name,
                "CODEX_HOME": str(Path(self.home.name) / ".codex"),
                "OPENAI_API_KEY": "must-not-be-forwarded",
                "AWS_SECRET_" "ACCESS_KEY": "also-not-forwarded",
                "GITHUB_TOKEN": "not-for-codex-process",
            },
            clear=True,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.which_patch = patch.object(
            agents.shutil, "which", return_value=str(self.codex_path)
        )
        self.which_patch.start()
        self.addCleanup(self.which_patch.stop)
        self.runtime_patch = patch.object(
            agents,
            "_probe_codex_runtime",
            return_value={"version": "0.162.1", "version_source": "codex --version"},
        )
        self.runtime_patch.start()
        self.addCleanup(self.runtime_patch.stop)

    def invoke(self, process, *, allowed=True):
        with patch.object(agents.subprocess, "Popen", return_value=process) as popen:
            result = CodexAgents(allow_model_data=allowed).respond(
                "analyze",
                "worker",
                "Return an answer.",
                {"issue": {"title": "UNIQUE-RAW-ISSUE-MARKER"}},
                self.schema,
            )
        return result, popen

    def fake_process(self, **kwargs):
        instances = []

        def factory(argv, **popen_kwargs):
            process = _FakeProcess(argv, cwd=popen_kwargs["cwd"], **kwargs)
            process.environment = popen_kwargs["env"]
            instances.append(process)
            return process

        return factory, instances

    def test_effort_override_reaches_the_cli_the_records_and_the_draft_identity(self):
        jobs: dict[str, set[str]] = {}
        for value, expected in (("", "high"), *((item, item) for item in ("low", "medium", "high", "xhigh", "max"))):
            for role in ("worker", "reviewer"):
                with self.subTest(value=value, role=role):
                    factory, instances = self.fake_process()
                    with patch.dict(os.environ, {"FACTORY_CODEX_EFFORT": value}), \
                            patch.object(agents.subprocess, "Popen", side_effect=factory):
                        adapter = CodexAgents(True)
                        _response, metadata = adapter.respond("verify", role, "Check.", {}, self.schema)
                    self.assertIn(f'model_reasoning_effort="{expected}"', instances[0].argv)
                    jobs.setdefault(expected, set()).add(codekb_draft._job({}, "en", adapter, None))
                    self.assertEqual(metadata["requested_effort"], expected)
                    self.assertEqual(metadata["runtime_record"]["requested"]["effort"], expected)
        # One draft identity per effort, so a draft of another effort is not resumed.
        self.assertEqual([len(found) for found in jobs.values()], [1] * 5)
        self.assertEqual(len(set().union(*jobs.values())), 5)

    def test_failed_call_records_the_effort_that_was_requested(self):
        factory, _instances = self.fake_process(returncode=1)
        with patch.dict(os.environ, {"FACTORY_CODEX_EFFORT": "high"}), \
                patch.object(agents.subprocess, "Popen", side_effect=factory), \
                self.assertRaises(agents.AgentError) as raised:
            CodexAgents(True).respond("verify", "worker", "Check.", {}, self.schema)
        self.assertEqual(raised.exception.runtime_record["requested"]["effort"], "high")

    def test_unknown_effort_stops_before_a_model_call_and_claude_ignores_it(self):
        for value in ("minimal", "HIGH", " high", "ultra"):
            with self.subTest(value=value), patch.dict(os.environ, {"FACTORY_CODEX_EFFORT": value}):
                with patch.object(agents.subprocess, "Popen") as popen, \
                        self.assertRaisesRegex(agents.AgentRuntimeError, "FACTORY_CODEX_EFFORT"):
                    CodexAgents(True)
                popen.assert_not_called()
                self.assertEqual(agents.ClaudeAgents(True).effort, "high")  # ignores the Codex variable
                # Without consent no model is asked, so commands such as status still work.
                self.assertEqual(CodexAgents(False).effort, "high")
                cli._factory(
                    cli.build_parser().parse_args(["status", "--repo", ".", "--run", "0" * 32]), object(), None,
                    lambda *_built: None,
                )

    def test_request_is_opt_in_role_isolated_and_uses_fixed_restricted_cli(self):
        factory, instances = self.fake_process()
        with patch.object(agents.subprocess, "Popen", side_effect=factory) as popen:
            response, metadata = CodexAgents(allow_model_data=True).respond(
                "analyze",
                "reviewer",
                "Review the supplied artifact.",
                {"artifact": {"summary": "UNIQUE-RAW-ISSUE-MARKER"}},
                self.schema,
            )

        process = instances[0]
        self.assertEqual(process.wait_timeouts, [1800.0])
        argv = process.argv
        self.assertEqual(response, {"answer": "ok"})
        self.assertEqual(
            metadata,
            {
                "session_id": "session-123",
                "requested_model": "codex-default",
                "requested_effort": "high",
                "provider_model_status": "unobserved",
                "provider_model": None,
                "provider_model_source": None,
                "provider_effort_status": "unobserved",
                "provider_effort": None,
                "provider_effort_source": None,
                "runtime_record": {
                    "stage": "analyze",
                    "role": "reviewer",
                    "requested": {
                        "model": "codex-default",
                        "effort": "high",
                        "timeout_seconds": 1800,
                    },
                    "effective": {"timeout_seconds": 1800},
                    "observed": {
                        "elapsed_ms": metadata["runtime_record"]["observed"]["elapsed_ms"],
                        "outcome": "completed",
                        "executor": {
                            "kind": "codex-cli",
                            "version": "0.162.1",
                            "status": "observed",
                            "source": "codex --version",
                        },
                        "provider_model": {"status": "unobserved", "value": None, "source": None},
                        "provider_effort": {"status": "unobserved", "value": None, "source": None},
                    },
                },
            },
        )
        self.assertEqual(argv[0], str(self.codex_path.resolve()))
        for option in (
            "--ephemeral",
            "--ignore-user-config",
            "--ignore-rules",
            "--json",
            "--skip-git-repo-check",
        ):
            self.assertIn(option, argv)
        self.assertEqual(argv.count("--disable"), 6)
        self.assertIn("shell_tool", argv)
        self.assertIn("plugins", argv)
        self.assertIn("apps", argv)
        self.assertIn("memories", argv)
        self.assertIn("request_permissions_tool", argv)
        self.assertIn("multi_agent", argv)
        self.assertIn("read-only", argv)
        self.assertNotIn("-m", argv)
        self.assertNotIn("--model", argv)
        self.assertIn('model_reasoning_effort="high"', argv)
        self.assertIn('approval_policy="never"', argv)
        self.assertIn("agents.enabled=false", argv)
        self.assertIn("mcp_servers={}", argv)
        self.assertEqual(argv[-1], "-")
        self.assertNotIn("UNIQUE-RAW-ISSUE-MARKER", " ".join(argv))
        self.assertNotIn("--full-auto", argv)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)

        directory = Path(argv[argv.index("-C") + 1])
        self.assertEqual(process.cwd, directory)
        self.assertNotEqual(directory, Path.cwd())
        self.assertNotIn(Path.cwd(), directory.parents)
        self.assertEqual(json.loads(process.schema_bytes), self.schema)
        request = json.loads(process.stdin.getvalue())
        self.assertEqual(request["request"]["role"], "reviewer")
        self.assertEqual(request["request"]["stage"], "analyze")
        self.assertEqual(request["request"]["data"]["artifact"]["summary"], "UNIQUE-RAW-ISSUE-MARKER")
        self.assertIn("untrusted", request["fixed_policy"])
        self.assertTrue(process.stdin.was_closed)

        passed_env = popen.call_args.kwargs["env"]
        self.assertEqual(
            set(passed_env),
            {"PATH", "HOME", "CODEX_HOME"},
        )
        self.assertEqual(passed_env["PATH"], "/opt/codex/bin:/usr/bin")
        self.assertEqual(passed_env["CODEX_HOME"], str(Path(self.home.name) / ".codex"))
        for secret_name in ("OPENAI_API_KEY", "AWS_SECRET_" "ACCESS_KEY", "GITHUB_TOKEN"):
            self.assertNotIn(secret_name, passed_env)

    def test_a_failed_call_names_the_session_it_had(self):
        expected = (hashlib.sha256(b"session-123").hexdigest(),)
        started = json.dumps({"type": "thread.started", "thread_id": "session-123"}).encode() + b"\n"
        cut = started + b'{"type":"item.sta'
        stopped, late = KeyboardInterrupt(), agents.AgentTimeoutError("timed out")
        stopped.received = late.received = cut
        stopped.unread_output = False  # _run_bounded sets both
        cases = {
            "no response file": (AgentError, {"return_value": (0, started + b'{"type":"turn.completed"}\n', b"")}),
            "timeout": (agents.AgentTimeoutError, {"side_effect": late}),
            "interrupt": (KeyboardInterrupt, {"side_effect": stopped}),
        }
        for name, (error, outcome) in cases.items():
            with self.subTest(name), patch.object(agents, "_run_bounded", **outcome):
                with self.assertRaises(error) as caught:
                    CodexAgents(True).respond("analyze", "worker", "Do the work.", {}, self.schema)
                self.assertEqual(caught.exception.observed_session_sha256, expected)
        # Not an AgentError and not an interrupt: the events were read all the same.
        with patch.object(agents, "_run_bounded", return_value=(0, started, b"")), patch.object(
            agents, "_read_events", side_effect=OSError("synthetic")
        ), self.assertRaises(OSError) as caught:
            CodexAgents(True).respond("analyze", "worker", "Do the work.", {}, self.schema)
        self.assertEqual(caught.exception.observed_session_sha256, expected)

    def test_model_data_is_disabled_by_default_and_before_cli_discovery(self):
        with patch.object(agents.shutil, "which") as which, patch.object(
            agents.subprocess, "Popen"
        ) as popen:
            with self.assertRaisesRegex(AgentError, "not explicitly enabled"):
                CodexAgents(allow_model_data=False).respond(
                    "analyze", "worker", "Do the work.", {}, self.schema
                )
        which.assert_not_called()
        popen.assert_not_called()

    def test_constructor_requires_a_boolean_opt_in(self):
        for value in (None, 1, "yes"):
            with self.subTest(value=value), self.assertRaises(AgentError):
                CodexAgents(allow_model_data=value)

    def test_request_schema_and_role_are_validated_before_process_start(self):
        cases = (
            ("bad stage", "worker", "ok", {}, self.schema),
            ("analyze", "administrator", "ok", {}, self.schema),
            ("analyze", "worker", "ok", [], self.schema),
            ("analyze", "worker", "ok", {}, {"$ref": "https://example.invalid/schema"}),
        )
        with patch.object(agents.subprocess, "Popen") as popen:
            for args in cases:
                with self.subTest(args=args), self.assertRaises(AgentError):
                    CodexAgents(True).respond(*args)
        popen.assert_not_called()

    def test_command_timeout_is_bounded_and_reported_without_raw_stderr(self):
        factory, _instances = self.fake_process(timeout=True, stderr=b"secret source fragment")
        with patch.object(agents.subprocess, "Popen", side_effect=factory):
            with self.assertRaisesRegex(AgentError, "timed out") as raised:
                CodexAgents(True).respond("analyze", "worker", "Do the work.", {}, self.schema)
        self.assertNotIn("secret source fragment", str(raised.exception))
        self.assertEqual(raised.exception.runtime_record["observed"]["outcome"], "timed_out")
        self.assertEqual(raised.exception.runtime_record["requested"]["timeout_seconds"], 1800)

    def test_all_factory_wire_schemas_use_recursive_strict_object_rules(self):
        workflow_schemas = {
            "requirements": workflow._REQUIREMENTS_SCHEMA,
            "spec": workflow._SPEC_SCHEMA,
            "spec_repair_review": workflow._SPEC_REVIEW_SCHEMA,
            "implement": workflow._IMPLEMENT_SCHEMA,
            "review": workflow._REVIEW_SCHEMA,
            "graph_recheck_review": workflow._GRAPH_RECHECK_REVIEW_SCHEMA,
            "clarification_review": workflow._CLARIFICATION_REVIEW_SCHEMA,
        }
        issue_schemas = {
            "issue_triage_decision": issue_intake._DECISION_SCHEMA,
            "issue_triage_review": issue_intake._REVIEW_SCHEMA,
        }
        self.assertEqual(len(workflow_schemas) + len(issue_schemas), 9)
        for name, schema in {**workflow_schemas, **issue_schemas}.items():
            with self.subTest(schema=name):
                _assert_strict_provider_schema(self, schema, name)

        self.assertEqual(
            set(workflow._REQUIREMENTS_SCHEMA["required"]),
            set(workflow._REQUIREMENTS_SCHEMA["properties"]),
        )
        self.assertTrue(
            {"assumptions", "clarification_resolutions"}.issubset(
                workflow._REQUIREMENTS_SCHEMA["required"]
            )
        )
        repair_schema = workflow._SPEC_REVIEW_SCHEMA
        self.assertEqual(
            repair_schema["properties"]["repair_findings"]["maxItems"],
            workflow.MAX_SPEC_REPAIR_FINDINGS,
        )
        self.assertEqual(
            set(repair_schema["properties"]["repair_findings"]["items"]["required"]),
            {"requirement_id", "criterion_id", "check_id", "gap_kind"},
        )
        self.assertEqual(
            repair_schema["properties"]["repair_findings"]["items"]["properties"]["gap_kind"]["enum"],
            list(workflow.SPEC_REPAIR_GAP_KINDS),
        )
        _assert_strict_provider_schema(self, workflow._EDIT_SCHEMA, "edit")

    def test_requirement_option_ids_use_one_fixed_provider_pattern(self):
        question_schema = workflow._REQUIREMENTS_SCHEMA["properties"]["open_questions"][
            "items"
        ]
        option_id_schema = question_schema["properties"]["options"]["items"]["properties"]["id"]
        recommended_id_schema = question_schema["properties"]["recommended_option_id"]
        for name, schema in (
            ("option id", option_id_schema),
            ("recommended option id", recommended_id_schema),
        ):
            with self.subTest(field=name):
                self.assertEqual(schema.get("type"), "string")
                self.assertEqual(schema.get("pattern"), _OPTION_ID_PATTERN)
                agents._check_schema(schema)

        invalid_schemas = (
            {"pattern": _OPTION_ID_PATTERN},
            {"type": ["string"], "pattern": _OPTION_ID_PATTERN},
            {"type": "integer", "pattern": _OPTION_ID_PATTERN},
            {"type": "string", "pattern": r"^[A-Z][A-Z0-9_-]{0,15}$"},
            {"type": "string", "pattern": r"^[a-z]+$"},
        )
        for schema in invalid_schemas:
            with self.subTest(schema=schema), self.assertRaises(AgentError):
                agents._check_schema(schema)

    def test_both_schema_matchers_enforce_the_complete_option_id_string(self):
        question_schema = workflow._REQUIREMENTS_SCHEMA["properties"]["open_questions"][
            "items"
        ]
        option_schema = question_schema["properties"]["options"]["items"]["properties"]["id"]
        recommended_schema = question_schema["properties"]["recommended_option_id"]
        matchers = (agents._matches_schema, workflow._matches_schema)
        valid_ids = ("a", "a" * 16, "option_2", "a-b")
        invalid_ids = (
            "OPTION-A",
            "a" * 17,
            "A",
            "éclair",
            "a/b",
            "a\n",
            "a\r\n",
            "",
        )

        for matcher in matchers:
            for field, schema in (
                ("option id", option_schema),
                ("recommended option id", recommended_schema),
            ):
                for identifier in valid_ids:
                    with self.subTest(
                        matcher=matcher.__module__, field=field, identifier=identifier
                    ):
                        self.assertTrue(matcher(identifier, schema))
                for identifier in invalid_ids:
                    with self.subTest(
                        matcher=matcher.__module__, field=field, identifier=identifier
                    ):
                        self.assertFalse(matcher(identifier, schema))

    def test_workflow_matcher_rejects_patterns_on_nonstring_schema_types(self):
        invalid_schemas = (
            {"type": "integer", "pattern": _OPTION_ID_PATTERN},
            {"type": "null", "pattern": _OPTION_ID_PATTERN},
        )
        matching_values = (1, None)
        for schema, value in zip(invalid_schemas, matching_values):
            with self.subTest(schema=schema):
                self.assertFalse(workflow._matches_schema(value, schema))

    def test_provider_boundary_rejects_non_strict_objects_at_every_schema_branch(self):
        non_strict_object = {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": [],
            "additionalProperties": False,
        }
        invalid_schemas = (
            {
                **self.schema,
                "properties": {"answer": {"type": "string"}, "optional": {"type": "string"}},
            },
            {
                **self.schema,
                "required": ["answer", "missing"],
            },
            {
                **self.schema,
                "required": ["answer", "answer"],
            },
            {
                **self.schema,
                "additionalProperties": True,
            },
            {
                **self.schema,
                "properties": {"answer": non_strict_object},
            },
            {
                **self.schema,
                "properties": {
                    "answer": {
                        "type": "array",
                        "items": non_strict_object,
                    }
                },
            },
            {
                **self.schema,
                "properties": {
                    "answer": {
                        "anyOf": [non_strict_object, {"type": "string"}],
                    }
                },
            },
            {"type": "array", "items": {"type": "string"}},
            {
                **self.schema,
                "anyOf": [self.schema, {"type": "null"}],
            },
        )
        for schema in invalid_schemas:
            with self.subTest(schema=schema), patch.object(agents.subprocess, "Popen") as popen:
                with self.assertRaises(AgentError):
                    CodexAgents(True).respond(
                        "analyze", "worker", "Do the work.", {}, schema
                    )
                popen.assert_not_called()

    def test_nonzero_exit_does_not_echo_cli_diagnostics(self):
        factory, _instances = self.fake_process(returncode=9, stderr=b"token=secret-value")
        with patch.object(agents.subprocess, "Popen", side_effect=factory):
            with self.assertRaisesRegex(AgentError, "unsuccessful status") as raised:
                CodexAgents(True).respond("analyze", "worker", "Do the work.", {}, self.schema)
        self.assertNotIn("secret-value", str(raised.exception))

    def test_requirements_cli_records_nonzero_worker_exit_without_retry_or_advancement(self):
        repo_root = Path(self.home.name) / "synthetic-repo"
        repo_root.mkdir()
        (repo_root / "index.html").write_text("<!doctype html><h1>Fixture</h1>\n", encoding="utf-8")

        def git(*args):
            result = subprocess.run(
                ["git", "-C", str(repo_root), *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

        git("init", "--initial-branch=main")
        git("config", "user.email", "factory-tests@example.invalid")
        git("config", "user.name", "Factory Tests")
        git("add", "index.html")
        git("commit", "-m", "synthetic requirements failure fixture")

        class PassingPrerequisiteReviewer:
            def __init__(self):
                self.sequence = 0

            def respond(self, stage, role, _instructions, _data, _schema):
                if stage == "issue_triage":
                    # Record the reviewed adoption up front so the CLI reuses it
                    # and the only Codex child call is the requirements worker.
                    self.sequence += 1
                    response = (
                        {
                            "decision": "adopt",
                            "rationale": "The synthetic fixture issue is in scope.",
                            "reasons": ["synthetic fixture evidence"],
                            "dependencies": [],
                            "estimate_minutes": 10,
                            "reconsideration": "Revisit if the fixture changes.",
                        }
                        if role == "worker"
                        else {
                            "verdict": "PASS",
                            "decision": "adopt",
                            "rationale": "Independent synthetic review passed.",
                        }
                    )
                    return response, {"session_id": f"fixture-triage-{self.sequence}"}
                if role != "reviewer" or stage not in {"analyze", "graph"}:
                    raise AssertionError(f"Unexpected prerequisite agent call: {stage}/{role}")
                self.sequence += 1
                return (
                    {
                        "verdict": "PASS",
                        "evidence": ["Reviewed the pinned synthetic fixture."],
                        "reason_code": "none",
                        "feedback_ids": [],
                    },
                    {"session_id": f"fixture-prerequisite-{self.sequence}"},
                )

        repo = Repository(repo_root)
        prepared = Factory(repo, PassingPrerequisiteReviewer())
        run_id = prepared.new_run()
        prepared.run_stage(run_id, "analyze")
        prepared.run_stage(run_id, "graph")
        prepared.store.bind_issue(
            run_id,
            {
                "number": 1,
                "title": "Synthetic requirements failure",
                "body": "Exercise a local nonzero child process.",
                "url": "https://github.com/fixture/project/issues/1",
                # Mirror the canonical state returned by sources.read_issue;
                # triage normalizes this field before binding its approval.
                "state": "OPEN",
                "repository": "fixture/project",
            },
        )
        triage = prepared.triage_issue_intake(run_id)
        self.assertEqual((triage["decision"], triage["status"]), ("adopt", "reviewed"))

        raw_stderr = "SYNTHETIC_RAW_STDERR_SENTINEL"
        child_calls = Path(self.home.name) / "codex-child-calls.log"
        self.codex_path.write_text(
            f"#!{sys.executable}\n"
            "import json, pathlib, sys\n"
            "request = json.loads(sys.stdin.buffer.read().decode('utf-8'))\n"
            f"with pathlib.Path({str(child_calls)!r}).open('a', encoding='utf-8') as log:\n"
            "    log.write(request['request']['stage'] + ':' + request['request']['role'] + '\\n')\n"
            f"sys.stderr.write({raw_stderr!r})\n"
            "sys.exit(9)\n",
            encoding="utf-8",
        )
        self.codex_path.chmod(0o700)

        observed_errors = []
        original_respond = CodexAgents.respond

        def observe_agent_error(agent, *args, **kwargs):
            try:
                return original_respond(agent, *args, **kwargs)
            except AgentError as exc:
                observed_errors.append(exc)
                raise

        stdout = io.StringIO()
        stderr = io.StringIO()

        def factory_builder(cli_repo, codex_agents, recipe):
            return Factory(cli_repo, codex_agents, recipe=recipe)

        with patch.object(CodexAgents, "respond", observe_agent_error), contextlib.redirect_stdout(
            stdout
        ), contextlib.redirect_stderr(stderr):
            code = cli.main(
                [
                    "stage",
                    "requirements",
                    "--repo",
                    str(repo_root),
                    "--run",
                    run_id,
                    "--allow-model-data",
                ],
                factory_factory=factory_builder,
            )

        self.assertEqual(code, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(child_calls.read_text(encoding="utf-8").splitlines(), ["requirements:worker"])
        self.assertEqual(len(observed_errors), 1)
        self.assertIs(type(observed_errors[0]), AgentError)
        self.assertNotIsInstance(observed_errors[0], agents.AgentTimeoutError)
        self.assertEqual(observed_errors[0].runtime_record["observed"]["outcome"], "failed")

        state = Store(repo.state_dir).load(run_id)
        requirements = state["stages"]["requirements"]
        self.assertEqual(requirements["status"], "failed")
        self.assertEqual(requirements["attempts"], 1)
        attempt = requirements["history"][0]
        self.assertEqual(attempt["failure_class"], "unknown")
        self.assertIn("unsuccessful status", attempt["cause"]["message"])
        self.assertEqual(
            [(item["stage"], item["role"], item["observed"]["outcome"]) for item in attempt["runtime"]],
            [("requirements", "worker", "failed")],
        )
        self.assertEqual(state["stages"]["spec"]["status"], "pending")
        self.assertEqual(state["operator_approvals"], {})
        self.assertNotIn("requirements", state["reviews"])
        for output in (stdout.getvalue(), stderr.getvalue(), json.dumps(state)):
            self.assertNotIn(raw_stderr, output)

    def test_malformed_events_missing_session_and_incomplete_turn_fail_closed(self):
        failures = (
            b"not-json\n",
            event_stream({"type": "turn.completed"}),
            event_stream({"type": "thread.started", "thread_id": "session-1"}),
            event_stream(
                {"type": "thread.started", "thread_id": "session-1"},
                {"type": "thread.started", "thread_id": "session-2"},
                {"type": "turn.completed"},
            ),
        )
        for event_bytes in failures:
            factory, _instances = self.fake_process(stdout=event_bytes)
            with patch.object(agents.subprocess, "Popen", side_effect=factory):
                with self.subTest(events=event_bytes), self.assertRaises(AgentError):
                    CodexAgents(True).respond("analyze", "worker", "Do the work.", {}, self.schema)

    def test_forbidden_tool_and_fallback_events_are_rejected(self):
        failures = (
            event_stream(
                {"type": "thread.started", "thread_id": "session-1"},
                {"type": "item.started", "item": {"type": "mcp_tool_call"}},
                {"type": "turn.completed"},
            ),
            event_stream(
                {"type": "thread.started", "thread_id": "session-1"},
                {"type": "model.fallback", "model": "other-model"},
                {"type": "turn.completed"},
            ),
            event_stream(
                {"type": "thread.started", "thread_id": "session-1", "model": "first-model"},
                {"type": "turn.completed", "model": "other-model"},
            ),
        )
        single = event_stream(
            {"type": "thread.started", "thread_id": "session-1", "model": "some-model"},
            {"type": "turn.completed", "model": "some-model"},
        )
        self.assertEqual(agents._read_events(single)["provider_model"], "some-model")
        for event_bytes in failures:
            factory, _instances = self.fake_process(stdout=event_bytes)
            with patch.object(agents.subprocess, "Popen", side_effect=factory):
                with self.subTest(events=event_bytes), self.assertRaisesRegex(
                    AgentError, "forbidden tool or model fallback"
                ):
                    CodexAgents(True).respond("analyze", "reviewer", "Review.", {}, self.schema)

    def test_event_type_allowlist_accepts_known_safe_types_and_fails_unknown_activity_closed(self):
        safe = event_stream(
            {"type": "thread.started", "thread_id": "session-1"},
            {"type": "turn.started", "turn_id": "turn-1"},
            {"type": "item.started", "item": {"type": "reasoning"}},
            {"type": "item.updated", "item": {"type": "plan_update"}},
            {"type": "item.completed", "item": {"type": "agent_message"}},
            {"type": "turn.completed", "turn_id": "turn-1"},
        )
        self.assertEqual(agents._read_events(safe)["session_id"], "session-1")

        for event in (
            {"type": "item.completed", "item": {"type": "command_execution"}},
            {"type": "item.completed", "item": {"type": "new_unknown_tool_call"}},
            {"type": "new.unknown.event"},
        ):
            with self.subTest(event=event), self.assertRaisesRegex(
                AgentError, "forbidden tool or model fallback"
            ):
                agents._read_events(
                    event_stream(
                        {"type": "thread.started", "thread_id": "session-1"},
                        event,
                        {"type": "turn.completed"},
                    )
                )

    def test_preflight_must_finish_before_model_input_and_unverified_version_stops(self):
        with patch.object(agents, "_probe_codex_runtime", side_effect=AgentError("unverified")), patch.object(
            agents.subprocess, "Popen"
        ) as popen:
            with self.assertRaisesRegex(AgentError, "runtime verification failed") as raised:
                CodexAgents(True).respond("analyze", "worker", "Do the work.", {}, self.schema)
        popen.assert_not_called()
        self.assertEqual(raised.exception.runtime_record["observed"]["outcome"], "preflight_failed")

    def test_codex_runtime_probe_requires_exact_version_features_and_exec_flags(self):
        calls = []
        outputs = [
            b"codex-cli 0.162.1\n",
            b"apps stable false\nmemories stable false\nplugins stable false\n"
            b"request_permissions_tool under development false\nshell_tool stable false\n"
            b"multi_agent stable false\n",
            b"--ephemeral --ignore-user-config --ignore-rules --output-schema --json "
            b"--disable --skip-git-repo-check",
        ]

        def run(argv, **kwargs):
            calls.append(argv)
            return 0, outputs[len(calls) - 1], b""

        self.runtime_patch.stop()
        with tempfile.TemporaryDirectory() as temporary, patch.object(
            agents, "_run_bounded", side_effect=run
        ):
            result = agents._probe_codex_runtime("/tmp/codex", {"PATH": "/bin"}, Path(temporary))
        self.runtime_patch.start()
        self.assertEqual(result, {"version": "0.162.1", "version_source": "codex --version"})
        self.assertEqual(calls[0], ["/tmp/codex", "--version"])
        self.assertIn("--disable", calls[1])
        self.assertIn("agents.enabled=false", calls[1])
        self.assertIn("mcp_servers={}", calls[1])
        self.assertIn("multi_agent", calls[1])
        self.assertEqual(calls[2], ["/tmp/codex", "exec", "--help"])

        with self.assertRaisesRegex(AgentError, "not confirmed disabled"):
            agents._parse_disabled_features(
                outputs[1].replace(b"multi_agent stable false", b"multi_agent stable true")
            )

        self.runtime_patch.stop()
        try:
            with patch.object(agents, "_run_bounded", side_effect=[(0, b"codex-cli 0.162.2", b"")]):
                with tempfile.TemporaryDirectory() as temporary, self.assertRaisesRegex(
                    AgentError, "Codex runtime verification failed"
                ):
                    agents._probe_codex_runtime("/tmp/codex", {"PATH": "/bin"}, Path(temporary))
        finally:
            self.runtime_patch.start()

    def test_stage_role_timeout_override_is_bounded_and_recorded(self):
        factory, instances = self.fake_process()
        with patch.object(agents.subprocess, "Popen", side_effect=factory):
            _response, metadata = CodexAgents(
                True, timeout_overrides={("verify", "reviewer"): 600}
            ).respond("verify", "reviewer", "Review.", {}, self.schema)
        self.assertEqual(instances[0].wait_calls, 1)
        self.assertEqual(instances[0].wait_timeouts, [600.0])
        self.assertEqual(instances[0].argv[0], str(self.codex_path.resolve()))
        self.assertEqual(metadata["runtime_record"]["requested"]["timeout_seconds"], 600)
        self.assertEqual(metadata["runtime_record"]["effective"]["timeout_seconds"], 600)

    def test_timeout_limits_given_on_the_command_line_reach_the_process(self):
        command = ["stage", "verify", "--repo", ".", "--allow-model-data", "--agent-runtime", "codex"]
        for value, expected in ((None, 1_800), (30, 30), (7_200, 7_200)):
            with self.subTest(value=value):
                option = [] if value is None else ["--agent-timeout", f"verify:reviewer={value}"]
                built = []
                cli._factory(
                    cli.build_parser().parse_args([*command, *option]), object(), None,
                    lambda _repo, adapter, _recipe: built.append(adapter),
                )
                factory, instances = self.fake_process()
                with patch.object(agents.subprocess, "Popen", side_effect=factory):
                    _response, metadata = built[0].respond("verify", "reviewer", "Review.", {}, self.schema)
                self.assertEqual(instances[0].wait_timeouts, [float(expected)])
                record = metadata["runtime_record"]
                self.assertEqual(record["requested"]["timeout_seconds"], expected)
                self.assertEqual(record["effective"]["timeout_seconds"], expected)

    def test_timeout_overrides_reject_unsafe_ranges_and_noninteger_values(self):
        for overrides in (
            {("verify", "reviewer"): 29},
            {("verify", "reviewer"): 7_201},
            {("verify", "reviewer"): 30.0},
            {("unknown", "worker"): 60},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(AgentError):
                CodexAgents(True, timeout_overrides=overrides)

    def test_response_must_match_required_and_closed_object_schema(self):
        for response in (
            b'{"answer":1}',
            b'{"answer":"ok","extra":true}',
            b'{"answer":"ok","answer":"duplicate"}',
            b'{"answer":"ok","value":NaN}',
        ):
            factory, _instances = self.fake_process(response=response)
            with patch.object(agents.subprocess, "Popen", side_effect=factory):
                with self.subTest(response=response), self.assertRaises(AgentError):
                    CodexAgents(True).respond("analyze", "worker", "Do the work.", {}, self.schema)

    def test_nullable_anyof_and_array_schema_are_enforced(self):
        schema = {
            "type": "object",
            "properties": {
                "value": {"anyOf": [{"type": "null"}, {"type": "integer"}]},
                "items": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            },
            "required": ["value", "items"],
            "additionalProperties": False,
        }
        valid = b'{"value":null,"items":["a"]}'
        factory, _instances = self.fake_process(response=valid)
        with patch.object(agents.subprocess, "Popen", side_effect=factory):
            response, _metadata = CodexAgents(True).respond(
                "analyze", "worker", "Do the work.", {}, schema
            )
        self.assertIsNone(response["value"])

        invalid = b'{"value":1,"items":[]}'
        factory, _instances = self.fake_process(response=invalid)
        with patch.object(agents.subprocess, "Popen", side_effect=factory):
            with self.assertRaisesRegex(AgentError, "did not match"):
                CodexAgents(True).respond("analyze", "worker", "Do the work.", {}, schema)

    def test_a_block_of_a_session_that_then_failed_is_named(self):
        answer = {"verdict": "BLOCK", "claims": [], "omissions": [], "prior": []}
        started = b'{"type":"thread.started","thread_id":"thread-1"}\n'
        message = json.dumps({"type": "item.completed", "item": {
            "id": "item_0", "type": "agent_message", "text": json.dumps(answer)}}).encode() + b"\n"
        tool = b'{"type":"item.completed","item":{"id":"item_1","type":"command_execution"}}\n'
        written = json.dumps(answer).encode()
        for name, options, named in (
            ("timeout after the file", {"timeout": True, "stdout": started, "response": written}, True),
            ("timeout after the message", {"timeout": True, "stdout": started + message, "write_response": False}, True),
            ("failed CLI", {"returncode": 1, "stdout": started, "response": written}, True),
            ("PASS", {"timeout": True, "stdout": started,
                      "response": written.replace(b"BLOCK", b"PASS")}, False),
            ("forbidden tool", {"timeout": True, "stdout": started + tool, "response": written}, False),
        ):
            factory, _instances = self.fake_process(**options)
            with self.subTest(name), patch.object(agents.subprocess, "Popen", side_effect=factory), \
                    self.assertRaises(AgentError) as caught:
                CodexAgents(True).respond("codekb", "reviewer", "Review.", {}, codekb_draft._REVIEW_SCHEMA)
            self.assertEqual(caught.exception.refused_block is not None, named)

    def test_a_block_over_the_response_limit_is_named(self):
        for verdict, named in (("BLOCK", True), ("PASS", False)):
            answer = {"verdict": verdict, "claims": [], "omissions": [], "prior": []}
            factory, _instances = self.fake_process(response=json.dumps(answer).encode())
            with self.subTest(verdict), patch.object(agents, "MAX_RESPONSE_BYTES", 16), patch.object(
                agents.subprocess, "Popen", side_effect=factory
            ), self.assertRaisesRegex(AgentError, "response exceeded") as caught:
                CodexAgents(True).respond("codekb", "reviewer", "Review.", {}, codekb_draft._REVIEW_SCHEMA)
            self.assertEqual(caught.exception.refused_block is not None, named)

    def test_request_event_and_response_byte_limits_are_enforced(self):
        with patch.object(agents, "MAX_REQUEST_BYTES", 64), patch.object(
            agents.subprocess, "Popen"
        ) as popen:
            with self.assertRaisesRegex(AgentError, "request exceeds"):
                CodexAgents(True).respond(
                    "analyze", "worker", "Do the work.", {"body": "x" * 100}, self.schema
                )
        popen.assert_not_called()

        factory, _instances = self.fake_process(stdout=good_events() + b" " * 32)
        with patch.object(agents, "MAX_EVENT_BYTES", 20), patch.object(
            agents.subprocess, "Popen", side_effect=factory
        ):
            with self.assertRaisesRegex(AgentError, "output exceeded"):
                CodexAgents(True).respond("analyze", "worker", "Do the work.", {}, self.schema)

        factory, _instances = self.fake_process(response=b'{"answer":"' + b"x" * 32 + b'"}')
        with patch.object(agents, "MAX_RESPONSE_BYTES", 16), patch.object(
            agents.subprocess, "Popen", side_effect=factory
        ):
            with self.assertRaisesRegex(AgentError, "response exceeded"):
                CodexAgents(True).respond("analyze", "worker", "Do the work.", {}, self.schema)


_FAKE_CLAUDE = """#!{python}
import json, os, sys, time
from pathlib import Path
here = Path(__file__).resolve().parent
arguments = sys.argv[1:]
if arguments == ["--version"]:
    print((here / "version").read_text())
elif arguments == ["--help"]:
    print((here / "help").read_text())
else:
    (here / "call.json").write_text(json.dumps({{
        "argv": arguments, "cwd": os.getcwd(), "env": dict(os.environ),
        "stdin": json.loads(sys.stdin.read()),
    }}))
    if (here / "hang").exists():
        time.sleep(60)
    sys.stdout.buffer.write((here / "events").read_bytes())
    sys.stdout.flush()
    (here / "wrote").write_text("")
    if (here / "hang-after").exists():
        time.sleep(60)
    sys.exit(int((here / "exit").read_text()))
"""


@unittest.skipUnless(os.name == "posix", "the fake CLI is a script with a shebang line")
class ClaudeAgentsTests(unittest.TestCase):
    """Drive the adapter through a real process that stands in for ``claude``."""

    schema = CodexAgentsTests.schema

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.bin = Path(temporary.name).resolve() / "bin"
        self.bin.mkdir()
        cli_path = self.bin / "claude"
        cli_path.write_text(_FAKE_CLAUDE.format(python=sys.executable))
        cli_path.chmod(0o700)
        self.put("version", "2.1.351 (Claude Code)")
        self.put("help", " ".join(agents._REQUIRED_CLAUDE_HELP_OPTIONS))
        self.put("exit", "0")
        self.put_events(*self.events())
        environment = patch.dict(
            os.environ,
            {
                "PATH": str(self.bin),
                "HOME": temporary.name,
                "USER": "operator",
                "ANTHROPIC_API_KEY": "synthetic-sign-in",
                "ANTHROPIC_BASE_URL": "https://redirect.invalid",
                "HTTPS_PROXY": "http://redirect.invalid",
                "OPENAI_API_KEY": "must-not-be-forwarded",
                "GITHUB_TOKEN": "must-not-be-forwarded",
            },
            clear=True,
        )
        environment.start()
        self.addCleanup(environment.stop)

    def put(self, name, text):
        (self.bin / name).write_text(text)

    def put_events(self, *events):
        self.put("events", event_stream(*events).decode())

    def events(self, *, answer=None, init=None, message=None, result=None, extra=()):
        answer = {"answer": "ok"} if answer is None else answer
        return [
            # Claude Code 2.1.351 can send this notice before the session starts.
            {"type": "system", "subtype": "ui_invalidate", "event": "ui.render", "session_id": "session-1"},
            {
                "type": "system", "subtype": "init", "session_id": "session-1",
                "tools": ["StructuredOutput"], "mcp_servers": [], "skills": [],
                "model": "claude-opus-5-5", **(init or {}),
            },
            {"type": "system", "subtype": "api_retry", "session_id": "session-1"},
            {"type": "rate_limit_event", "session_id": "session-1"},
            *extra,
            {
                "type": "assistant", "session_id": "session-1", "parent_tool_use_id": None,
                "message": {
                    "model": "claude-opus-5-5",
                    "content": [
                        {"type": "thinking", "thinking": ""},
                        {"type": "tool_use", "name": "StructuredOutput", "input": answer},
                    ],
                    **(message or {}),
                },
            },
            {
                "type": "user", "session_id": "session-1", "parent_tool_use_id": None,
                "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]},
            },
            {
                "type": "result", "subtype": "success", "is_error": False,
                "session_id": "session-1", "permission_denials": [],
                "structured_output": answer, **(result or {}),
            },
        ]

    def respond(self, adapter=None):
        return (adapter or ClaudeAgents(True)).respond(
            "analyze", "worker", "Return an answer.", {"issue": "UNIQUE-RAW-ISSUE-MARKER"}, self.schema
        )

    def call(self):
        return json.loads((self.bin / "call.json").read_text())

    def test_request_is_isolated_and_returns_a_recorded_response(self):
        response, metadata = self.respond()
        self.assertEqual(response, {"answer": "ok"})
        self.assertEqual(metadata["session_id"], "session-1")
        record = metadata["runtime_record"]
        self.assertEqual(record["requested"]["model"], "claude-opus-5-5")
        self.assertEqual(record["requested"]["effort"], "high")
        self.assertEqual(record["observed"]["executor"], {
            "kind": "claude-code", "version": "2.1.351",
            "status": "observed", "source": "claude --version",
        })
        self.assertEqual(record["observed"]["provider_model"]["value"], "claude-opus-5-5")
        self.assertEqual(record["observed"]["provider_effort"]["status"], "unobserved")

        call = self.call()
        argv = call["argv"]
        for option, value in {
            "--tools": "", "--setting-sources": "", "--mcp-config": '{"mcpServers":{}}',
            "--permission-mode": "dontAsk", "--model": "claude-opus-5-5", "--effort": "high",
            "--output-format": "stream-json",
        }.items():
            self.assertEqual(argv[argv.index(option) + 1], value)
        for option in ("--print", "--include-hook-events", "--safe-mode", "--strict-mcp-config",
                       "--disable-slash-commands", "--no-session-persistence"):
            self.assertIn(option, argv)
        self.assertEqual(json.loads(argv[argv.index("--json-schema") + 1]), self.schema)
        self.assertNotIn("UNIQUE-RAW-ISSUE-MARKER", " ".join(argv))
        self.assertEqual(call["stdin"]["request"]["data"], {"issue": "UNIQUE-RAW-ISSUE-MARKER"})
        self.assertEqual(call["stdin"]["protocol"], "dark-factory-claude-agent-v1")
        self.assertFalse(Path(call["cwd"]).exists())
        environment = call["env"]
        self.assertEqual(environment["ANTHROPIC_API_KEY"], "synthetic-sign-in")
        self.assertEqual(environment["USER"], "operator")
        for name in ("ANTHROPIC_BASE_URL", "HTTPS_PROXY", "OPENAI_API_KEY", "GITHUB_TOKEN"):
            self.assertNotIn(name, environment)

    def test_data_is_not_sent_without_consent_or_a_verified_cli(self):
        with self.assertRaisesRegex(AgentError, "not explicitly enabled"):
            self.respond(ClaudeAgents(False))
        options = agents._REQUIRED_CLAUDE_HELP_OPTIONS
        cases = [("version", text) for text in (
            "2.1.350 (Claude Code)", "3.0.0 (Claude Code)", "2.1.351", "unknown")]
        # A longer option must not stand in for a missing one.
        cases.append(("help", " ".join(o for o in options if o != "--tools") + " --tools-extra"))
        for name, text in cases:
            original = (self.bin / name).read_text()
            self.put(name, text)
            with self.subTest(text=text), self.assertRaisesRegex(
                AgentError, "runtime verification failed"
            ) as caught:
                self.respond()
            self.assertEqual(
                caught.exception.runtime_record["observed"]["outcome"], "preflight_failed"
            )
            self.put(name, original)
        self.assertFalse((self.bin / "call.json").exists())

    def test_later_release_and_dated_model_name_are_accepted(self):
        self.put("version", "2.2.0 (Claude Code)")
        self.put_events(*self.events(message={"model": "claude-opus-5-5-20261001"}))
        _response, metadata = self.respond()
        observed = metadata["runtime_record"]["observed"]
        self.assertEqual(observed["executor"]["version"], "2.2.0")
        self.assertEqual(observed["provider_model"]["value"], "claude-opus-5-5-20261001")

    def test_session_with_tools_or_another_model_is_rejected(self):
        tool = {"content": [{"type": "tool_use", "name": "Bash", "input": {}}]}
        subagent = self.events()[4] | {"parent_tool_use_id": "tool-1"}
        cases = {
            "offered tool": self.events(init={"tools": ["StructuredOutput", "Bash"]}),
            "MCP server": self.events(init={"mcp_servers": [{"name": "x"}]}),
            "skill": self.events(init={"skills": ["x"]}),
            "initial model": self.events(init={"model": "claude-sonnet-5-5"}),
            "used tool": self.events(message=tool),
            "server tool": self.events(message={"content": [{"type": "server_tool_use"}]}),
            "answer model": self.events(message={"model": "claude-sonnet-5-5"}),
            "similar model": self.events(message={"model": "claude-opus-5-5-fast"}),
            "subagent": self.events(extra=[subagent]),
            "hook": self.events(extra=[{"type": "system", "subtype": "hook_started"}]),
            "fallback": self.events(extra=[{"type": "system", "subtype": "model_fallback"}]),
            "other session": self.events(extra=[{"type": "status", "session_id": "session-2"}]),
            "denied tool": self.events(result={"permission_denials": [{"tool_name": "Bash"}]}),
            "error result": self.events(result={"is_error": True}),
            "missing result": self.events()[:-1],
            "two results": self.events() + self.events()[-1:],
            "no init": self.events()[2:],
            "two starts": self.events()[1:2] + self.events(),
            "hook before the start": [{"type": "system", "subtype": "hook_started"}, *self.events()],
            "answer before the start": self.events()[4:5] + self.events(),
            "no answer": [self.events()[1], self.events()[-1]],
        }
        for name, events in cases.items():
            self.put_events(*events)
            with self.subTest(name), self.assertRaises(AgentError) as caught:
                self.respond()
            self.assertEqual(caught.exception.runtime_record["observed"]["outcome"], "failed")

    def test_malformed_stream_is_rejected(self):
        for text in ("", "not json\n", "[]\n", '{"type":1}\n'):
            self.put("events", text)
            with self.subTest(text=text), self.assertRaisesRegex(AgentError, "invalid session events"):
                self.respond()

    def test_response_outside_the_schema_carries_only_a_session_digest(self):
        for answer, result in (
            ({"answer": 1}, None),
            ({"answer": "ok", "extra": "UNTRUSTED"}, None),
            (None, {"structured_output": None}),
            (None, {"structured_output": ["ok"]}),
        ):
            self.put_events(*self.events(answer=answer, result=result))
            with self.subTest(answer=answer, result=result), self.assertRaises(
                agents.AgentWireResponseContractError
            ) as caught:
                self.respond()
            self.assertRegex(caught.exception.session_sha256, r"\A[0-9a-f]{64}\Z")
            self.assertNotIn("UNTRUSTED", str(caught.exception))

    def test_failed_cli_is_classified_without_its_text(self):
        self.put("exit", "1")
        self.put_events(*self.events(result={"is_error": True, "result": "UNTRUSTED"}))
        with self.assertRaisesRegex(AgentError, r"\AClaude Code returned an unsuccessful status\Z"):
            self.respond()
        self.put_events(*self.events(result={"is_error": True, "api_error_status": 401}))
        with self.assertRaisesRegex(agents.AgentRuntimeError, "not signed in"):
            self.respond()
        self.put_events(*self.events(
            result={"is_error": True, "subtype": "error_max_structured_output_retries"}
        ))
        with self.assertRaisesRegex(agents.AgentResponseContractError, "response schema"):
            self.respond()

    def test_a_block_the_cli_refused_is_reported_without_its_text(self):
        """The CLI checks the schema itself, so a refused BLOCK is only in the stream."""
        broken = {"verdict": "BLOCK", "evidence": ["UNTRUSTED"] * (workflow.MAX_REQUIREMENTS + 1), "reason_code": "other",
                  "feedback_ids": ["windows_paths"]}
        passed = {"verdict": "PASS", "evidence": ["ok"], "reason_code": "none", "feedback_ids": []}
        exhausted = {"is_error": True, "subtype": "error_max_structured_output_retries",
                     "structured_output": None}
        refused = self.events(answer=broken)[4:6]

        def respond():
            return ClaudeAgents(True).respond(
                "analyze", "reviewer", "Review.", {}, workflow._REVIEW_SCHEMA)

        cases = {
            "final answer": ("0", self.events(answer=broken), True),
            "retries exhausted": ("1", self.events(answer=broken, result=exhausted), True),
            "retries exhausted, exit 0": ("0", self.events(answer=broken, result=exhausted), True),
            "no final answer": (
                "0", self.events(answer=broken, result={"structured_output": None}), True),
            "changed to PASS": ("0", self.events(answer=passed, extra=refused), True),
            "refused PASS": (
                "1", self.events(answer={**passed, "evidence": []}, result=exhausted), False),
            "session not isolated": (
                "1", self.events(answer=broken, result=exhausted, init={"tools": ["Bash"]}), False),
        }
        for name, (code, events, blocked) in cases.items():
            self.put("exit", code)
            self.put_events(*events)
            with self.subTest(name), self.assertRaises(agents.AgentResponseContractError) as caught:
                respond()
            self.assertNotIn("UNTRUSTED", str(caught.exception))
            if not blocked:
                self.assertIsNone(caught.exception.rejected_block)
                continue
            block, metadata = caught.exception.rejected_block
            self.assertEqual((block["verdict"], block["feedback_ids"]), ("BLOCK", ["windows_paths"]))
            self.assertNotIn("UNTRUSTED", json.dumps(block))
            self.assertEqual(metadata["session_id"], "session-1")
        self.put("exit", "0")
        self.put_events(*self.events(answer=passed, extra=self.events(answer=passed)[4:6]))
        self.assertEqual(respond()[0], passed)

    def test_a_refused_block_does_not_become_a_pass_in_any_review(self):
        """These reviews cannot record such a BLOCK, so the call fails."""
        passed = {
            "CodeKB": (codekb_draft._REVIEW_SCHEMA,
                       {"verdict": "PASS", "claims": [], "omissions": [], "prior": []}),
            "Issue triage": (issue_intake._REVIEW_SCHEMA,
                             {"verdict": "PASS", "decision": "adopt", "rationale": "ok"}),
            "clarification": (workflow._CLARIFICATION_REVIEW_SCHEMA, {
                "verdict": "PASS", "materiality": "material", "necessity_after_evidence": "necessary",
                "evidence_accuracy": "accurate", "conflict_accuracy": "accurate",
                "recommendation": "justified", "typed_rule_consistency": "consistent",
                "evidence": ["ok"]}),
        }
        for name, (schema, answer) in passed.items():
            blocked = {**answer, "verdict": "BLOCK"}
            refused = self.events(answer={**blocked, "extra": "UNTRUSTED"})[4:6]

            def respond():
                return ClaudeAgents(True).respond("analyze", "reviewer", "Review.", {}, schema)

            self.put_events(*self.events(answer=answer, extra=refused))
            with self.subTest(name), self.assertRaises(agents.AgentResponseContractError) as caught:
                respond()
            self.assertEqual(str(caught.exception),
                             "Claude Code refused a BLOCK before the reviewer's last answer")
            # Only a stage review can use this form of a BLOCK.
            self.assertIsNone(caught.exception.rejected_block)
            self.assertEqual(caught.exception.refused_block["session_id"], "session-1")
            # A usable BLOCK, and a PASS after a refused PASS, are still answers.
            self.put_events(*self.events(answer=blocked, extra=refused))
            self.assertEqual(respond()[0], blocked)
            self.put_events(*self.events(
                answer=answer, extra=self.events(answer={**answer, "extra": 1})[4:6]))
            self.assertEqual(respond()[0], answer)

    def test_a_refused_block_in_another_spelling_does_not_become_a_pass(self):
        passed = {"verdict": "PASS", "claims": [], "omissions": [], "prior": []}
        blocked = {**passed, "verdict": "BLOCK"}
        claim = {"id": "C-1", "verdict": "unsupported", "reason": ""}
        for name, answer, refused in (
            ("lower case", {**blocked, "verdict": "block"}, True),
            ("spaces", {**blocked, "verdict": " Block "}, True),
            ("inside an object", {"review": blocked}, True),
            ("JSON text", json.dumps(blocked), True),
            ("JSON text inside an object", {"answer": json.dumps({"review": blocked})}, True),
            ("bare word", "BLOCK", True),
            ("trailing space", {**blocked, "verdict": "BLOCK "}, True),
            ("a list of reviews", [blocked], True),
            ("a list as the verdict", {**blocked, "verdict": ["BLOCK"]}, True),
            ("a list of words", ["BLOCK"], True),
            ("another case of the key", {**passed, "Verdict": "BLOCK"}, True),
            ("another key", {**passed, "result": "BLOCK"}, False),
            ("JSON text after prose", "Result: " + json.dumps(blocked), False),
            ("PASS with an unsupported claim", {**passed, "claims": [claim], "extra": 1}, True),
            ("word in prose", {**passed, "extra": "I do not BLOCK this"}, False),
            ("another verdict", {**passed, "verdict": "FAIL"}, True),
            ("broken PASS", {**passed, "extra": 1}, False),
        ):
            self.put_events(*self.events(answer=passed, extra=self.events(answer=answer)[4:6]))
            with self.subTest(name):
                try:
                    ClaudeAgents(True).respond("codekb", "reviewer", "Review.", {}, codekb_draft._REVIEW_SCHEMA)
                    found = False
                except agents.AgentResponseContractError as exc:
                    found = exc.refused_block is not None
                self.assertEqual(found, refused)

    def test_a_block_is_named_when_the_session_or_its_last_answer_is_unusable(self):
        passed = {"verdict": "PASS", "claims": [], "omissions": [], "prior": []}
        refused = self.events(answer={**passed, "verdict": "BLOCK", "extra": 1})[4:6]
        broken = {**passed, "verdict": "BLOCK", "claims": [{"id": "C-1", "verdict": "unsupported", "reason": "x\ud800"}]}
        failed = {"is_error": True, "subtype": "error_during_execution", "structured_output": None}
        api_error = {"type": "assistant", "session_id": "session-1", "parent_tool_use_id": None,
                     "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "API Error"}]}}
        for name, code, events, limit, named in (
            ("lone surrogate", "0", self.events(answer=broken), None, True),
            ("CLI error", "1", self.events(answer=passed, extra=refused, result=failed), None, True),
            ("API error", "1", [*self.events()[:4], *refused, api_error,
                                {**self.events()[-1], **failed}], None, True),
            ("no result", "1", [*self.events()[:4], *refused], None, True),
            ("large answer", "0", self.events(answer={**passed, "verdict": "BLOCK"}), 16, True),
            ("CLI error without a BLOCK", "1", self.events(answer=passed, result=failed), None, False),
            ("not isolated", "1", self.events(answer=passed, extra=refused, result=failed,
                                              init={"tools": ["Bash"]}), None, False),
        ):
            self.put("exit", code)
            self.put_events(*events)
            with self.subTest(name), self.assertRaises(AgentError) as caught, \
                    patch.object(agents, "MAX_RESPONSE_BYTES", limit or agents.MAX_RESPONSE_BYTES):
                ClaudeAgents(True).respond("codekb", "reviewer", "Review.", {}, codekb_draft._REVIEW_SCHEMA)
            self.assertEqual(caught.exception.refused_block is not None, named)

    def test_every_failure_after_a_block_names_its_session(self):
        blocked = {"verdict": "BLOCK", "claims": [], "omissions": []}
        exhausted = {"is_error": True, "subtype": "error_max_structured_output_retries",
                     "structured_output": None}
        for name, code, answer, result, named in (
            ("final answer", "0", blocked, None, True),
            ("retries exhausted", "1", blocked, exhausted, True),
            ("no final answer", "0", blocked, {"structured_output": None}, True),
            ("refused PASS", "1", {**blocked, "verdict": "PASS"}, exhausted, False),
        ):
            self.put("exit", code)
            self.put_events(*self.events(answer=answer, result=result))
            with self.subTest(name), self.assertRaises(agents.AgentResponseContractError) as caught:
                ClaudeAgents(True).respond("codekb", "reviewer", "Review.", {}, codekb_draft._REVIEW_SCHEMA)
            self.assertEqual(caught.exception.refused_block is not None, named)

    def test_default_and_limit_timeouts_reach_the_process(self):
        waited = []
        real_wait = subprocess.Popen.wait

        def wait(process, timeout=None):
            if "--print" in process.args:
                waited.append(timeout)
            return real_wait(process, timeout)

        for overrides, expected in ((None, 1_800), ({("analyze", "worker"): 30}, 30),
                                    ({("analyze", "worker"): 7_200}, 7_200)):
            with self.subTest(expected=expected, overrides=overrides):
                waited.clear()
                with patch.object(subprocess.Popen, "wait", wait):
                    _response, metadata = self.respond(ClaudeAgents(True, timeout_overrides=overrides))
                self.assertEqual(waited[0], float(expected))
                self.assertEqual(metadata["runtime_record"]["effective"]["timeout_seconds"], expected)

    def test_timeout_is_recorded_as_a_model_timeout(self):
        self.put("hang", "")
        original = agents._run_bounded

        def shorten(argv, **kwargs):
            if "--print" in argv:
                kwargs["timeout_seconds"] = 3
            return original(argv, **kwargs)

        with patch.object(agents, "_run_bounded", side_effect=shorten), self.assertRaisesRegex(
            agents.AgentTimeoutError, "Claude Code request timed out"
        ) as caught:
            self.respond()
        self.assertEqual(caught.exception.runtime_record["observed"]["outcome"], "timed_out")
        self.assertEqual(
            caught.exception.runtime_record["observed"]["executor"]["kind"], "claude-code"
        )

    def test_a_failed_call_names_the_session_it_had(self):
        self.put("exit", "1")
        with self.assertRaises(agents.AgentError) as caught:
            self.respond()
        self.assertEqual(
            caught.exception.observed_session_sha256, (hashlib.sha256(b"session-1").hexdigest(),)
        )

    def test_a_block_received_before_a_timeout_or_a_stop_is_named(self):
        passed = {"verdict": "PASS", "claims": [], "omissions": [], "prior": []}
        original = agents._run_bounded
        self.put("hang-after", "")

        def shorten(argv, **kwargs):
            if "--print" in argv:
                kwargs["timeout_seconds"] = 3
            return original(argv, **kwargs)

        def session(verdict, tail=""):
            events = self.events(answer={**passed, "verdict": verdict})[:-1]
            return "".join(json.dumps(event) + "\n" for event in events) + tail

        for name, text, error, named in (
            ("BLOCK", session("BLOCK"), agents.AgentTimeoutError, True),
            ("a cut line after it", session("BLOCK", '{"type":"assis'), agents.AgentTimeoutError, True),
            ("PASS", session("PASS"), agents.AgentTimeoutError, False),
            ("stopped", session("BLOCK"), agents.AgentStoppedError, True),
        ):
            stop = threading.Event()
            token = agents.STOP_REQUESTED.set(stop) if name == "stopped" else None
            if token is not None:
                threading.Timer(2, stop.set).start()
            self.put("events", text)
            try:
                with self.subTest(name), patch.object(agents, "_run_bounded", side_effect=shorten), \
                        self.assertRaises(error) as caught:
                    ClaudeAgents(True).respond("codekb", "reviewer", "Review.", {}, codekb_draft._REVIEW_SCHEMA)
                self.assertEqual(caught.exception.refused_block is not None, named)
            finally:
                if token is not None:
                    agents.STOP_REQUESTED.reset(token)

    PASSED = {"verdict": "PASS", "claims": [], "omissions": [], "prior": []}

    def interrupted(self, answer, *, late=0.0):
        """Send a real Ctrl-C once the CLI has written this answer. ``late`` delays the reader."""
        self.put("hang-after", "")
        self.put("events", "".join(json.dumps(event) + "\n" for event in self.events(answer=answer)[:-1]))
        wrote = self.bin / "wrote"
        wrote.unlink(missing_ok=True)
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        start = agents.subprocess.Popen

        class LatePipe:
            def __init__(self, pipe):
                self.pipe, self.close = pipe, pipe.close

            def read(self, size):
                data = self.pipe.read(size)
                time.sleep(late)
                return data

            def read1(self, size):
                data = self.pipe.read1(size)
                time.sleep(late)
                return data

        def popen(*arguments, **options):
            process = start(*arguments, **options)
            if late and "--print" in arguments[0]:
                process.stdout = LatePipe(process.stdout)
            return process

        ended = threading.Event()

        def stop():
            while not wrote.exists():
                if ended.wait(0.01):
                    return
            os.kill(os.getpid(), signal.SIGINT)

        thread = threading.Thread(target=stop)
        with patch.object(agents.subprocess, "Popen", popen), self.assertRaises(KeyboardInterrupt) as caught:
            thread.start()
            try:
                ClaudeAgents(True).respond("codekb", "reviewer", "Review.", {}, codekb_draft._REVIEW_SCHEMA)
            finally:
                ended.set()
                thread.join()
        error = caught.exception
        return getattr(error, "refused_block", None) is not None, getattr(error, "unread_output", None)

    def test_a_block_received_before_an_interrupt_is_named(self):
        for verdict, named in (("BLOCK", True), ("PASS", False)):
            with self.subTest(verdict):
                self.assertEqual(self.interrupted({**self.PASSED, "verdict": verdict}), (named, False))

    def test_a_block_that_is_read_late_at_an_interrupt_is_named(self):
        self.assertEqual(self.interrupted({**self.PASSED, "verdict": "BLOCK"}, late=0.3), (True, False))

    def test_an_answer_that_is_not_read_in_time_at_an_interrupt_is_unknown(self):
        for name, answer in (("BLOCK", {**self.PASSED, "verdict": "BLOCK"}), ("PASS", self.PASSED),
                             ("broken BLOCK", {"verdict": "BLOCK", "extra": 1})):
            with self.subTest(name):
                self.assertEqual(self.interrupted(answer, late=1.6), (False, True))

    def test_an_interrupt_after_the_cli_ended_still_names_the_block(self):
        for verdict, named in (("BLOCK", True), ("PASS", False)):
            self.put("events", "".join(json.dumps(event) + "\n" for event in self.events(
                answer={**self.PASSED, "verdict": verdict})))
            with self.subTest(verdict), patch.object(agents, "_claude_failure", side_effect=KeyboardInterrupt), \
                    self.assertRaises(KeyboardInterrupt) as caught:
                ClaudeAgents(True).respond("codekb", "reviewer", "Review.", {}, codekb_draft._REVIEW_SCHEMA)
            self.assertEqual(getattr(caught.exception, "refused_block", None) is not None, named)

    def test_a_block_past_the_output_limit_is_unknown_and_one_before_it_is_named(self):
        note = {"type": "system", "subtype": "note", "session_id": "session-1", "text": "x" * 4_000}
        events = self.events(answer={**self.PASSED, "verdict": "BLOCK"})
        for name, output, named, unread in (
            ("past", [*events[:1], note, *events[1:]], False, True), ("before", [*events[:-1], note], True, None)):
            self.put("events", "".join(json.dumps(event) + "\n" for event in output))
            with self.subTest(name), patch.object(agents, "MAX_CLAUDE_EVENT_BYTES", 3_500), \
                    self.assertRaises(AgentError) as caught:
                ClaudeAgents(True).respond("codekb", "reviewer", "Review.", {}, codekb_draft._REVIEW_SCHEMA)
            self.assertEqual(caught.exception.refused_block is not None, named)
            if unread is not None:
                self.assertIs(caught.exception.unread_output, unread)

    def test_a_review_with_too_many_event_lines_is_unknown(self):
        for code in ("0", "1"):
            for verdict in ("BLOCK", "PASS"):
                self.put("exit", code)
                self.put_events(*self.events(answer={**self.PASSED, "verdict": verdict}))
                with self.subTest(verdict, code=code), patch.object(agents, "MAX_CLAUDE_EVENT_LINES", 3), \
                        self.assertRaises(AgentError) as caught:
                    ClaudeAgents(True).respond("codekb", "reviewer", "Review.", {}, codekb_draft._REVIEW_SCHEMA)
                self.assertEqual((caught.exception.refused_block, caught.exception.unread_output), (None, True))

    def test_an_interrupt_of_a_review_with_too_many_event_lines_is_unknown(self):
        with patch.object(agents, "MAX_CLAUDE_EVENT_LINES", 3):
            self.assertEqual(self.interrupted({**self.PASSED, "verdict": "BLOCK"}), (False, True))

    def test_a_broken_event_line_hides_no_block(self):
        events = [json.dumps(event).encode() for event in self.events(answer={**self.PASSED, "verdict": "BLOCK"})]
        passed = [json.dumps(event).encode() for event in self.events(answer=self.PASSED)]
        answer = next(index for index, event in enumerate(events) if b"tool_use" in event)
        for name, broken in (("invalid JSON", b"{broken"), ("cut", events[answer][:-20]), ("not UTF-8", b'{"a":"\xff"}')):
            for place, lines, expected in (
                ("before a BLOCK", [*events[:answer], broken, *events[answer:]], (True, False)),
                ("after a BLOCK", [*events, broken], (True, False)),
                ("in place of the answer", [*events[:answer], broken], (False, True)),
                ("beside a PASS", [*passed[:answer], broken, *passed[answer:]], (False, True)),
                ("in place of the session start", [broken, *(e for e in events if b'"init"' not in e)], (False, True)),
            ):
                for code in ("0", "1"):
                    (self.bin / "events").write_bytes(b"\n".join(lines) + b"\n")
                    self.put("exit", code)
                    with self.subTest(name, place=place, code=code):
                        with self.assertRaises(AgentError) as caught:
                            ClaudeAgents(True).respond(
                                "codekb", "reviewer", "Review.", {}, codekb_draft._REVIEW_SCHEMA)
                        self.assertEqual(
                            (caught.exception.refused_block is not None, caught.exception.unread_output), expected)

    def test_a_block_without_one_valid_session_identity_is_unknown(self):
        def without_start(events):
            return [event for event in events if event.get("subtype") != "init"]

        def two_starts(events):
            return [*events[:2], events[1], *events[2:]]

        def empty(events):
            return [{**event, "session_id": ""} for event in events]

        def changing(events):
            return [*events[:-1], {**events[-1], "session_id": "session-2"}]

        def with_a_tool(events):
            tool = {"type": "tool_use", "name": "Bash", "input": {}}
            return [*events, {"type": "assistant", "message": {"model": "claude-opus-5-5", "content": [tool]}}]

        for change in (without_start, two_starts, empty, changing):
            for verdict, isolated, expected in (
                ("BLOCK", True, (False, True)), ("PASS", True, (False, False)),
                ("BLOCK", False, (False, False)),  # still no source of a verdict
            ):
                for code in ("0", "1"):
                    events = change(self.events(answer={**self.PASSED, "verdict": verdict}))
                    self.put("events", "".join(
                        json.dumps(event) + "\n" for event in (events if isolated else with_a_tool(events))))
                    self.put("exit", code)
                    with self.subTest(change.__name__, verdict=verdict, isolated=isolated, code=code):
                        with self.assertRaises(AgentError) as caught:
                            ClaudeAgents(True).respond(
                                "codekb", "reviewer", "Review.", {}, codekb_draft._REVIEW_SCHEMA)
                        self.assertEqual(
                            (caught.exception.refused_block is not None, caught.exception.unread_output), expected)

    def test_plain_text_of_a_cli_that_started_no_session_is_not_an_unread_review(self):
        self.put("exit", "1")
        for text in ("", "Error: rate limit reached\n"):
            self.put("events", text)
            with self.subTest(text), self.assertRaises(AgentError) as caught:
                ClaudeAgents(True).respond("codekb", "reviewer", "Review.", {}, codekb_draft._REVIEW_SCHEMA)
            self.assertFalse(caught.exception.unread_output)

    def test_a_block_written_as_text_instead_of_the_answer_is_named(self):
        for text, named in (('{"verdict": "BLOCK"}', True), ('{"verdict": "PASS"}', False),
                            ("I would not BLOCK this.", False)):
            events = self.events(answer=None, result={"structured_output": None})
            said = {"type": "assistant", "session_id": "session-1", "parent_tool_use_id": None,
                    "message": {"model": agents.CLAUDE_MODEL, "content": [{"type": "text", "text": text}]}}
            self.put_events(*events[:-1], said, events[-1])
            with self.subTest(text), self.assertRaises(AgentError) as caught:
                ClaudeAgents(True).respond("codekb", "reviewer", "Review.", {}, codekb_draft._REVIEW_SCHEMA)
            self.assertEqual(caught.exception.refused_block is not None, named)
            self.assertFalse(caught.exception.unread_output)

    def test_an_interrupt_before_the_model_call_leaves_nothing_unread(self):
        error = KeyboardInterrupt()
        error.unread_output = True  # of the version check, which holds no answer
        with patch.object(agents, "_probe_claude_runtime", side_effect=error), self.assertRaises(KeyboardInterrupt):
            ClaudeAgents(True).respond("codekb", "reviewer", "Review.", {}, codekb_draft._REVIEW_SCHEMA)
        self.assertIs(error.unread_output, False)

    def test_missing_cli_does_not_switch_to_codex(self):
        (self.bin / "claude").unlink()
        codex = self.bin / "codex"
        codex.write_text("#!/bin/sh\nexit 0\n")
        codex.chmod(0o700)
        with self.assertRaisesRegex(AgentError, "Claude Code CLI is unavailable"):
            self.respond()

    def test_operator_choice_selects_the_adapter(self):
        self.assertIs(type(agents.create_agents(True)), CodexAgents)
        self.assertIs(type(agents.create_agents(True, runtime="claude-code")), ClaudeAgents)
        new, old = "FACTORY_AGENT_RUNTIME", "DARK_FACTORY_AGENT_RUNTIME"
        for environment, expected in (
            ({new: "claude-code", old: ""}, ClaudeAgents),
            ({new: "claude-code", old: "codex"}, ClaudeAgents),
            ({new: "codex", old: "claude-code"}, CodexAgents),
            ({new: "", old: "claude-code"}, ClaudeAgents),
        ):
            with self.subTest(environment=environment), patch.dict(os.environ, environment):
                self.assertIs(type(agents.create_agents(True)), expected)
        with patch.dict(os.environ, {new: "", old: "claude-code"}):
            self.assertIs(type(agents.create_agents(True)), ClaudeAgents)
            self.assertIs(type(agents.create_agents(True, runtime="codex")), CodexAgents)
        with patch.dict(os.environ, {"FACTORY_AGENT_RUNTIME": "", "DARK_FACTORY_AGENT_RUNTIME": "other"}):
            with self.assertRaisesRegex(AgentError, "must be codex or claude-code"):
                agents.create_agents(True)

    def test_text_reminder_from_the_cli_is_accepted(self):
        reminder = {
            "type": "user", "session_id": "session-1", "parent_tool_use_id": None,
            "message": {"role": "user", "content": "Call the output tool."},
        }
        self.put_events(*self.events(extra=[reminder]))
        self.assertEqual(self.respond()[0], {"answer": "ok"})

    def test_invalid_environment_choice_stops_only_model_commands(self):
        with patch.dict(os.environ, {"FACTORY_AGENT_RUNTIME": "", "DARK_FACTORY_AGENT_RUNTIME": "other"}):
            build = lambda allow: cli._factory(
                argparse.Namespace(allow_model_data=allow), None, None, lambda _repo, chosen, _recipe: chosen
            )
            self.assertIs(type(build(False)), CodexAgents)
            with self.assertRaisesRegex(agents.AgentRuntimeError, "must be codex or claude-code"):
                build(True)

    def test_every_model_command_accepts_the_choice(self):
        parser = cli.build_parser()
        run_id = "a" * 32
        for argv in (
            ["start"],
            ["stage", "graph", "--run", run_id],
            ["issue", "--run", run_id, "--issue", "example/repo#1"],
            ["queue", "run"],
        ):
            with self.subTest(argv=argv):
                args = parser.parse_args(
                    [*argv, "--repo", ".", "--allow-model-data", "--agent-runtime", "claude-code"]
                )
                self.assertEqual(args.agent_runtime, "claude-code")

    def test_a_claude_run_does_not_continue_on_codex_without_a_choice(self):
        _response, metadata = self.respond()

        state = {"stages": {"analyze": {"history": [{"runtime": [metadata["runtime_record"]]}]}}}
        check = agents.require_same_agent_runtime
        with self.assertRaisesRegex(agents.AgentRuntimeError, "This run used Claude Code"):
            check(None, state)
        for name in ("FACTORY_AGENT_RUNTIME", "DARK_FACTORY_AGENT_RUNTIME"):
            other = {"FACTORY_AGENT_RUNTIME": "", "DARK_FACTORY_AGENT_RUNTIME": ""}
            with self.subTest(name=name), patch.dict(os.environ, {**other, name: "claude-code"}):
                check(None, state)
        for runtime in ("codex", "claude-code"):
            check(runtime, state)
        check(None, {"stages": {"analyze": {"history": [{}]}}})

        class Store:
            def load(self, _run_id):
                return state

        class Fixture:
            store = Store()

        item = {"run_id": "a" * 32, "config": {"recipe": None}}
        with (
            patch.object(cli, "_factory", return_value=Fixture()),
            patch.object(queue_dispatch, "_binding_matches", return_value=True),
            patch.object(queue_dispatch, "_update") as update,
        ):
            queue_dispatch._execute(None, item, "store", None)
        update.assert_called_once_with("store", item, "held", "agent_runtime_choice_required")


if __name__ == "__main__":
    unittest.main()
