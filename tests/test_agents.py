import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import agents
from factory.agents import AgentError, CodexAgents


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


class _CaptureStdin(io.BytesIO):
    def close(self):
        self.was_closed = True


class _FakeProcess:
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
        argv = process.argv
        self.assertEqual(response, {"answer": "ok"})
        self.assertEqual(
            metadata,
            {
                "session_id": "session-123",
                "requested_model": "gpt-6-luna",
                "requested_effort": "max",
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
                        "model": "gpt-6-luna",
                        "effort": "max",
                        "timeout_seconds": 180,
                    },
                    "effective": {"timeout_seconds": 180},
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
        self.assertIn("gpt-6-luna", argv)
        self.assertIn('model_reasoning_effort="max"', argv)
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
        self.assertEqual(raised.exception.runtime_record["requested"]["timeout_seconds"], 180)

    def test_nonzero_exit_does_not_echo_cli_diagnostics(self):
        factory, _instances = self.fake_process(returncode=9, stderr=b"token=secret-value")
        with patch.object(agents.subprocess, "Popen", side_effect=factory):
            with self.assertRaisesRegex(AgentError, "unsuccessful status") as raised:
                CodexAgents(True).respond("analyze", "worker", "Do the work.", {}, self.schema)
        self.assertNotIn("secret-value", str(raised.exception))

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
                {"type": "thread.started", "thread_id": "session-1"},
                {"type": "turn.completed", "model": "other-model"},
            ),
        )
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

    def test_timeout_overrides_reject_unsafe_ranges_and_noninteger_values(self):
        for overrides in (
            {("verify", "reviewer"): 29},
            {("verify", "reviewer"): 1_801},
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


if __name__ == "__main__":
    unittest.main()
