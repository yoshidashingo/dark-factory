"""A --workspace run runs static checks on the unreviewed candidate, with a fake Docker Engine."""

from __future__ import annotations

import copy
import io
import json
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import test_implement_evidence_retry as retry
import test_worker_refusal as refusal
import test_workspace_read as read
from factory import branch, cli, preview, workflow
from factory.agents import AgentError
from factory.state import StateError, workspace_checks_valid

_IMAGE_ID = "sha256:" + "a" * 64
_CONTAINER = "b" * 64
_APP_ARGV = refusal._RECIPE["argv"]
_LINT = ["python3", "-I", "lint.py"]
_OUTPUT = "lint.py:3: error E100 marker_line_of_the_failing_check"
_BASE_RECIPE = refusal._RECIPE


def _result(code=0, stdout="", stderr="", *, timed_out=False, truncated=False):
    return {
        "returncode": code, "timed_out": timed_out, "stdout": stdout, "stderr": stderr,
        "stdout_bytes": len(stdout), "stderr_bytes": len(stderr),
        "stdout_truncated": truncated, "stderr_truncated": False, "duration_seconds": 0.1,
    }


class FakeDocker:
    """Answer the Docker CLI calls of one deployment and keep what was asked."""

    def __init__(self, checks=(), *, fail=()):
        self.checks = list(checks)  # results of the check commands, in order
        self.fail = set(fail)  # "image", "run", "probe", "remove"
        self.commands = []
        self.runs = []
        self.snapshots = []
        self.name = None
        self.running = False

    def __call__(self, command, *, timeout, output_limit=4096, environment=None, input_data=None):
        args = command[3:]
        self.commands.append(args)
        if args[:2] == ["image", "inspect"]:
            if "image" in self.fail:
                return _result(1)
            return _result(0, _IMAGE_ID if args[-1] == "{{.Id}}" else "{}")
        if args[0] == "run":
            if "run" in self.fail:
                return _result(125, stderr="Error response from daemon: synthetic")
            self.runs.append(args)
            self.name = next(a for a in args if a.startswith("--name=")).partition("=")[2]
            self.running = True
            source = next(a for a in args if a.startswith("type=bind")).split("src=")[1].split(",")[0]
            self.snapshots.append({
                str(p.relative_to(source)): p.read_text(encoding="utf-8")
                for p in Path(source).rglob("*") if p.is_file()
            })
            return _result(0, _CONTAINER + "\n")
        if args[0] == "exec":
            if args[-2:] == ["-c", "pass"]:
                return _result(1 if "probe" in self.fail or not self.running else 0)
            item = self.checks.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        if args[0] in {"stop", "rm"}:
            if "remove" in self.fail:
                return _result(1)
            self.running = False
            return _result(0, args[-1] + "\n")
        if args[0] == "ps":
            if "remove" in self.fail and self.running:
                return _result(0, f"{_CONTAINER} {self.name}\n" if "id=" in args[4] else f"{self.name}\n")
            return _result(0, "")
        raise AssertionError(args)


class WorkspaceCheckTests(unittest.TestCase):
    git = refusal.WorkerRefusalTests.git
    git_text = refusal.WorkerRefusalTests.git_text
    calls = staticmethod(retry.ImplementEvidenceRetryTests.calls)
    history = read.WorkspaceReadTests.history
    reuse_worker_session = read.WorkspaceReadTests.reuse_worker_session
    assert_reuse_refused = read.WorkspaceReadTests.assert_reuse_refused

    def setUp(self):
        refusal.WorkerRefusalTests.setUp(self)
        recipe = copy.deepcopy(_BASE_RECIPE)
        recipe["checks"].append(
            {"id": "lint", "category": "static", "description": "Lint.", "argv": _LINT}
        )
        patcher = patch.object(refusal, "_RECIPE", recipe)
        patcher.start()
        self.addCleanup(patcher.stop)

    def start(self, workers, **options):
        # A tracked .env file would keep any snapshot from being exported.
        return read.WorkspaceReadTests.start(self, workers, **{"dotenv": False, **options})

    def docker(self, *checks, fail=()):
        fake = FakeDocker(checks, fail=fail)
        for name, value in (
            ("_check_local_docker", lambda environment: ("default", "unix:///fake", environment)),
            ("_bounded_process", fake),
            ("_REMOVE_SETTLE_SECONDS", 0.05),
        ):
            patcher = patch.object(preview, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return fake

    def implement(self, workers, **options):
        factory, run_id = self.start([*workers], **options)
        factory.run_stage(run_id, "implement")
        return factory, run_id

    def record(self, factory, run_id, index=-1):
        return self.history(factory, run_id)[index]["workspace"]["checks"]

    def assert_not_saved(self, factory, run_id, text="marker_line_of_the_failing_check"):
        self.assertNotIn(text, json.dumps(factory.store.load(run_id)))
        self.assertNotIn(text, json.dumps(cli._safe_status(factory.status(run_id))))

    def test_a_failed_check_goes_back_to_the_worker_and_the_fix_goes_to_review(self):
        fake = self.docker(_result(1, _OUTPUT), _result(0))
        factory, run_id = self.implement([read._edit("Broken.\n"), read._edit("Fixed.\n", request_round=False)])

        first, second = self.calls(factory, "worker")
        self.assertNotIn("check_failures", first["data"])
        self.assertEqual(
            second["data"]["check_failures"],
            [{"check_id": "lint", "exit_code": 1, "timed_out": False, "stdout": _OUTPUT}],
        )
        self.assertEqual(second["data"]["checked_candidate"][0]["content"], "Broken.\n")
        self.assertIs(second["schema"], workflow._IMPLEMENT_SCHEMA)
        self.assertEqual([snapshot["README.md"] for snapshot in fake.snapshots], ["Broken.\n", "Fixed.\n"])
        [review] = self.calls(factory, "reviewer")
        self.assertIn("Fixed.", json.dumps(review["data"]))
        self.assertNotIn("marker_line", json.dumps(review["data"]))
        self.assertNotIn("exit_code", json.dumps(review["data"]))
        self.assertIn("Static checks were run", review["instructions"])
        self.assertNotIn("No check or test has been executed", review["instructions"])
        self.assertEqual(
            self.record(factory, run_id),
            {
                "stop_reason": "no_failed_check", "fix_rounds": 1, "final_candidate_checked": True,
                "checks_not_run": 0,
                "runs": [
                    [{"id": "lint", "exit_code": 1, "timed_out": False}],
                    [{"id": "lint", "exit_code": 0, "timed_out": False}],
                ],
            },
        )
        [attempt] = cli._safe_status(factory.status(run_id))["stages"]["implement"]["history"]
        self.assertEqual(attempt["workspace"]["checks"], self.record(factory, run_id))
        self.assert_not_saved(factory, run_id)
        self.assertIsNone(self.git_text("branch", "--list", "factory/*") or None)

    def test_the_container_only_waits_and_has_the_preview_isolation(self):
        fake = self.docker(_result(0))
        self.implement([read._edit()])

        [run] = fake.runs
        for flag in (
            "--rm", "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true", "--user=65534:65534", "--memory=512m",
            "--memory-swap=512m", "--cpus=1", "--pids-limit=64", "--ulimit=nofile=256:256",
            "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777", "--no-healthcheck",
        ):
            self.assertIn(flag, run)
        self.assertTrue(any(a.startswith("type=bind") and "readonly" in a for a in run))
        self.assertIn("--workdir=/tmp", run)
        self.assertIn("time.sleep", " ".join(run))
        # The application of the recipe is never started, and only the static check runs.
        self.assertNotIn("http.server", json.dumps(fake.commands))
        executed = [c for c in fake.commands if c[0] == "exec" and c[-2:] != ["-c", "pass"]]
        self.assertEqual([c[-len(_LINT):] for c in executed], [_LINT])
        self.assertFalse(fake.running)

    def test_fix_rounds_are_bounded(self):
        self.docker(_result(1, "a"), _result(1, "b"), _result(1, "c"))
        factory, run_id = self.implement(
            [read._edit("One.\n"), *(read._edit(f"{n}.\n", request_round=False) for n in ("Two", "Three"))]
        )
        self.assertEqual(len(self.calls(factory, "worker")), 3)
        record = self.record(factory, run_id)
        self.assertEqual(
            (record["stop_reason"], record["fix_rounds"], record["final_candidate_checked"]),
            ("round_limit", 2, True),
        )
        self.assertEqual(self.history(factory, run_id)[-1]["status"], "passed")

    def test_every_risk_band_runs_and_one_condition_restricts_them(self):
        self.assertEqual(workflow.WORKSPACE_EXECUTION_BANDS, {"low", "medium", "high", "unknown"})
        for band in ("low", "medium", "high", "unknown"):
            for restricted in (False, True):
                with self.subTest(band=band, restricted=restricted):
                    self.setUp()
                    fake = self.docker(_result(0))
                    bands = workflow.WORKSPACE_EXECUTION_BANDS - ({band} if restricted else set())
                    factory, run_id = self.start([read._edit()])
                    original = workflow.Factory._candidate_risk
                    calls = []

                    def once(factory_, *args):
                        # Only the decision to execute sees the band; the saved report stays real.
                        values = original(factory_, *args)
                        calls.append(None)
                        if len(calls) > 1:
                            return values
                        return (*values[:3], {**values[3], "band": band})

                    with patch.object(workflow, "WORKSPACE_EXECUTION_BANDS", bands), patch.object(
                        workflow.Factory, "_candidate_risk", once
                    ):
                        factory.run_stage(run_id, "implement")
                    self.assertEqual(len(fake.runs), int(not restricted))
                    for run in fake.runs:
                        self.assertIn("--network=none", run)
                        self.assertIn("--read-only", run)
                    self.assertEqual(
                        self.record(factory, run_id)["stop_reason"],
                        "risk_band" if restricted else "no_failed_check",
                    )

    def test_a_high_risk_candidate_is_run_only_with_the_option(self):
        for workspace in (True, False):
            with self.subTest(workspace=workspace):
                self.setUp()
                fake = self.docker(_result(0))
                factory, run_id = self.implement(
                    [read._edit("import os\n", path="conftest.py", request_round=workspace)],
                    reviews=(retry._PASS, retry._PASS), workspace=workspace,
                )
                artifact = factory.store.load(run_id)["stages"]["implement"]["artifact"]
                self.assertEqual(artifact["change_risk"]["band"], "high")
                self.assertEqual(len(fake.runs), int(workspace))
                self.assertEqual(bool(fake.commands), workspace)

    def test_a_fix_that_raises_the_risk_is_run_too(self):
        fake = self.docker(_result(1, "x"), _result(0))
        factory, run_id = self.implement(
            [read._edit(), read._edit("import os\n", path="conftest.py", request_round=False)],
            reviews=(retry._PASS, retry._PASS),
        )
        self.assertEqual(len(fake.runs), 2)
        record = self.record(factory, run_id)
        self.assertEqual((record["stop_reason"], record["final_candidate_checked"]), ("no_failed_check", True))

    def test_docker_failures_are_not_a_pass_and_the_candidate_is_still_reviewed(self):
        for fail in ("image", "run", "probe"):
            with self.subTest(fail):
                self.setUp()
                fake = self.docker(fail=(fail,))
                factory, run_id = self.implement([read._edit()])
                record = self.record(factory, run_id)
                self.assertEqual(
                    (record["stop_reason"], record["final_candidate_checked"], record["runs"]),
                    ("container_unavailable", False, []),
                )
                self.assertFalse(fake.running)
                self.assertEqual(len(self.calls(factory, "reviewer")), 1)
                self.assertIn(
                    "No check or test has been executed", self.calls(factory, "reviewer")[0]["instructions"]
                )

    def test_a_missing_docker_command_is_recorded(self):
        def missing(*_args, **_kwargs):
            raise preview.PreviewError("local preview command could not be started")

        with patch.object(preview, "_bounded_process", missing):
            factory, run_id = self.implement([read._edit()])
        self.assertEqual(self.record(factory, run_id)["stop_reason"], "container_unavailable")

    def test_a_container_that_stops_during_checks_gives_no_finding(self):
        fake = self.docker(_result(1, _OUTPUT))
        original = fake.__call__

        def stops(command, **options):
            result = original(command, **options)
            if command[3:][:1] == ["exec"] and command[-len(_LINT):] == _LINT:
                fake.running = False
            return result

        with patch.object(preview, "_bounded_process", stops):
            factory, run_id = self.implement([read._edit()])
        self.assertEqual(len(self.calls(factory, "worker")), 1)
        self.assertEqual(self.record(factory, run_id)["stop_reason"], "container_unavailable")

    def test_an_unconfirmed_cleanup_fails_the_attempt(self):
        self.docker(_result(0), fail=("remove",))
        factory, run_id = self.start([read._edit()])
        with self.assertRaises(StateError) as caught:
            factory.run_stage(run_id, "implement")
        self.assertIsNotNone(cli._preview_leftover(caught.exception))
        [entry] = self.history(factory, run_id)
        self.assertEqual(entry["status"], "failed")
        self.assertEqual(entry["workspace"]["checks"]["stop_reason"], "cleanup_unconfirmed")
        self.assertEqual(self.calls(factory, "reviewer"), [])

    def test_an_interrupt_removes_the_container_and_records_no_result(self):
        fake = self.docker(KeyboardInterrupt())
        factory, run_id = self.start([read._edit()])
        with self.assertRaises(KeyboardInterrupt):
            factory.run_stage(run_id, "implement")
        self.assertFalse(fake.running)
        [entry] = self.history(factory, run_id)
        self.assertNotEqual(entry["status"], "passed")
        record = entry["workspace"]["checks"]
        self.assertEqual(
            (record["stop_reason"], record["final_candidate_checked"], record["runs"]),
            ("not_finished", False, []),
        )

    def test_a_timed_out_check_is_reported_and_the_container_is_replaced(self):
        fake = self.docker(_result(-9, timed_out=True), _result(0))
        factory, run_id = self.implement([read._edit("Loop.\n"), read._edit(request_round=False)])
        self.assertTrue(self.calls(factory, "worker")[1]["data"]["check_failures"][0]["timed_out"])
        self.assertTrue(self.record(factory, run_id)["runs"][0][0]["timed_out"])
        self.assertEqual(len(fake.runs), 2)

    def test_the_total_time_is_bounded(self):
        fake = self.docker(_result(-9, timed_out=True))
        with patch.object(workflow, "MAX_WORKSPACE_CHECK_SECONDS", 5):
            factory, run_id = self.implement([read._edit()])
        self.assertEqual(self.record(factory, run_id)["stop_reason"], "time_limit")
        self.assertEqual(len(self.calls(factory, "worker")), 1)
        with patch.object(workflow, "MAX_WORKSPACE_CHECK_SECONDS", 0):
            self.setUp()
            fake = self.docker()
            factory, run_id = self.implement([read._edit()])
        self.assertEqual((fake.commands, self.record(factory, run_id)["stop_reason"]), ([], "time_limit"))

    def test_a_command_that_could_not_run_is_not_fed_back(self):
        cases = {
            "not found": (_result(127), "check_unavailable"),
            "cli": (preview.PreviewError("gone"), "container_unavailable"),
        }
        for name, (item, reason) in cases.items():
            with self.subTest(name):
                self.setUp()
                self.docker(item)
                factory, run_id = self.implement([read._edit()])
                self.assertEqual(len(self.calls(factory, "worker")), 1)
                self.assertEqual(self.record(factory, run_id)["stop_reason"], reason)

    def test_output_is_screened_and_bounded(self):
        secret = "ghp_" + "A1" * 20
        colored = "gh\x1b[31mp_" + "A1" * 20
        long = "head_marker\n" + "x" * 20_000 + "\ntail_marker"
        self.docker(_result(1, long, f"token {secret}"), _result(1, colored), _result(0))
        factory, run_id = self.implement(
            [read._edit("One.\n"), *(read._edit(f"{n}.\n", request_round=False) for n in ("Two", "Three"))]
        )
        _first, second, third = self.calls(factory, "worker")
        [failure] = second["data"]["check_failures"]
        self.assertEqual(failure["stderr_omitted"], "credential_like_text")
        self.assertTrue(failure["stdout"].startswith("head_marker"))
        self.assertTrue(failure["stdout"].endswith("tail_marker"))
        self.assertLessEqual(len(failure["stdout"].encode()), preview.MAX_CHECK_STREAM_BYTES + 10)
        self.assertEqual(third["data"]["check_failures"][0]["stdout_omitted"], "credential_like_text")
        for call in factory.agents.calls:
            self.assertNotIn("A1A1A1", json.dumps(call["data"]))

    def test_the_output_of_one_run_is_bounded_in_all(self):
        outcome = preview.CandidateCheckOutcome()
        for number in range(8):
            preview._add_failure(outcome, f"c{number}", _result(1, "y" * 10_000, "z" * 10_000))
        self.assertLessEqual(
            len(json.dumps(outcome.failures)), preview.MAX_CHECK_FEEDBACK_JSON_BYTES + 8 * 200
        )
        self.assertEqual(outcome.failures[-1]["stdout_omitted"], "size_limit")

    def test_no_summary_made_after_check_output_is_saved(self):
        short = "AssertionError: 1 != 2"
        for name, later in {
            "fixed": [_result(0)],
            "second fix dropped": [_result(1, short)],
        }.items():
            with self.subTest(name):
                self.setUp()
                self.docker(_result(1, short), *later)
                fix = read._edit("Fixed.\n", request_round=False)
                fix["summary"] = f"Fixed {short}"
                workers = [read._edit("Broken.\n"), fix]
                if name == "second fix dropped":
                    workers.append({**fix, "summary": f"Again {short}"})
                factory, run_id = self.implement(workers)
                self.assert_not_saved(factory, run_id, short)
                self.assertEqual(
                    factory.store.load(run_id)["stages"]["implement"]["artifact"]["summary"],
                    preview.REVISED_SUMMARY,
                )

    def test_the_first_summary_is_kept_when_its_candidate_goes_to_review(self):
        self.docker(_result(1, "x"))
        factory, run_id = self.implement([read._edit(), read._edit(request_round=False)])
        artifact = factory.store.load(run_id)["stages"]["implement"]["artifact"]
        self.assertEqual(artifact["summary"], "fixture")

    def test_screening_a_crafted_output_stays_fast(self):
        text = ("a." * 32_768)
        started = time.monotonic()
        self.assertIsNotNone(preview._excerpt(text, True))
        self.assertLess(time.monotonic() - started, 5)  # the quadratic URL rule took over 20 seconds
        self.assertIsNone(preview._excerpt("see https://user:pw@example.invalid/x", False))

    def test_checks_that_could_not_run_are_not_reported_as_run(self):
        self.docker(_result(127))
        factory, run_id = self.implement([read._edit()])
        self.assertFalse(self.record(factory, run_id)["final_candidate_checked"])
        [review] = self.calls(factory, "reviewer")
        self.assertIn("No check or test has been executed", review["instructions"])
        self.assertNotIn("Static checks were run", review["instructions"])

    def test_failures_found_before_the_time_limit_are_not_sent(self):
        recipe = refusal._RECIPE
        recipe["checks"].append({"id": "lint2", "category": "static", "description": "Lint.", "argv": _LINT})
        fake = self.docker(_result(1, _OUTPUT), _result(-9, timed_out=True))
        with patch.object(workflow, "MAX_WORKSPACE_CHECK_SECONDS", 20):
            factory, run_id = self.implement([read._edit()])
        self.assertEqual(fake.checks, [])
        self.assertEqual(len(self.calls(factory, "worker")), 1)
        self.assertEqual(self.record(factory, run_id)["stop_reason"], "time_limit")

    def test_a_fix_that_fails_the_edit_checks_keeps_the_checked_candidate(self):
        for name, fix, reason in (
            ("invalid", {"summary": "x", "edits": [{"path": ".env", "content": "A=1\n"}]}, "fix_rejected"),
            ("same", read._edit("Broken.\n", request_round=False), "no_change"),
        ):
            with self.subTest(name):
                self.setUp()
                self.docker(_result(1, "x"))
                factory, run_id = self.implement([read._edit("Broken.\n"), fix])
                artifact = factory.store.load(run_id)["stages"]["implement"]["artifact"]
                self.assertEqual(artifact["edits"][0]["content"], "Broken.\n")
                self.assertEqual(self.record(factory, run_id)["stop_reason"], reason)

    def test_no_reviewer_may_answer_in_the_session_of_a_fix_round(self):
        self.docker(_result(1, "x"), _result(0))
        factory, run_id = self.start([read._edit("One.\n"), read._edit("Two.\n", request_round=False)])
        self.reuse_worker_session(factory, 1, 1)
        self.assert_reuse_refused(factory, run_id)

    def test_a_failed_fix_call_still_excludes_its_session(self):
        self.docker(_result(1, "x"), _result(0))
        error = AgentError("Codex request timed out")
        error.observed_session_sha256 = (workflow._review_session_sha256("failed-fixer"),)
        factory, run_id = self.start([read._edit("One.\n"), error, read._edit("Two.\n")])
        respond = factory.agents.respond

        def reuse(stage, role, instructions, data, schema):
            response, metadata = respond(stage, role, instructions, data, schema)
            if stage == "implement" and role == "reviewer":
                metadata = {"session_id": "failed-fixer"}
            return response, metadata

        factory.agents.respond = reuse
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement")
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement")
        self.assertEqual(len(self.history(factory, run_id)), 2)
        self.assert_reuse_refused_message(factory, run_id)

    def assert_reuse_refused_message(self, factory, run_id):
        self.assertIn(
            "Reviewer session identity was reused", self.history(factory, run_id)[-1]["cause"]["message"]
        )

    def test_without_a_static_check_or_the_option_nothing_runs(self):
        fake = self.docker()
        factory, run_id = self.implement([read._edit(request_round=False)], workspace=False)
        self.assertEqual(fake.commands, [])
        self.assertNotIn("workspace", factory.store.load(run_id)["stages"]["implement"]["artifact"])
        self.assertIn(
            "No check or test has been executed", self.calls(factory, "reviewer")[0]["instructions"]
        )

        self.setUp()
        refusal._RECIPE["checks"].pop()
        fake = self.docker()
        factory, run_id = self.implement([read._edit()])
        self.assertEqual(fake.commands, [])
        self.assertEqual(self.record(factory, run_id)["stop_reason"], "no_static_checks")

    def test_a_snapshot_that_cannot_be_exported_is_recorded(self):
        fake = self.docker()
        with patch.object(branch, "export_candidate_snapshot", side_effect=branch.BranchError("no")):
            factory, run_id = self.implement([read._edit()])
        self.assertEqual(fake.commands, [])
        self.assertEqual(self.record(factory, run_id)["stop_reason"], "snapshot_unavailable")

    def test_a_tracked_sensitive_file_keeps_the_candidate_from_being_exported(self):
        fake = self.docker()
        factory, run_id = self.implement([read._edit()], dotenv=True)
        self.assertEqual(fake.commands, [])
        self.assertEqual(self.record(factory, run_id)["stop_reason"], "snapshot_unavailable")

    def test_the_candidate_snapshot_holds_additions_and_deletions(self):
        factory, run_id = self.start([])
        edits = branch.validate_edits(
            self.repo, self.revision,
            [
                {"path": "m00.txt", "content": None},
                {"path": "new/dir/a.txt", "content": "added\n"},
                {"path": "README.md", "content": "changed\n"},
            ],
        )
        target = branch.export_candidate_snapshot(
            self.repo, self.revision, edits, self.root.resolve() / "snapshot"
        )
        self.assertFalse((target / "m00.txt").exists())
        self.assertEqual((target / "new/dir/a.txt").read_text(), "added\n")
        self.assertEqual((target / "README.md").read_text(), "changed\n")
        self.assertEqual((self.repo_root / "README.md").read_text().splitlines()[0], refusal._SOURCE_CANARY)
        self.assertEqual((target / "new/dir").stat().st_mode & 0o777, 0o755)

    def test_the_record_holds_no_output(self):
        good = {
            "stop_reason": "round_limit", "fix_rounds": 2, "final_candidate_checked": True,
            "checks_not_run": 0, "runs": [[{"id": "lint", "exit_code": 1, "timed_out": False}]],
        }
        self.assertTrue(workspace_checks_valid(good))
        self.assertFalse(workspace_checks_valid({**good, "stop_reason": "passed"}))
        bad = copy.deepcopy(good)
        bad["runs"][0][0]["stdout"] = "x"
        self.assertFalse(workspace_checks_valid(bad))


class WorkspaceNotChosenTests(unittest.TestCase):
    git = refusal.WorkerRefusalTests.git
    git_text = refusal.WorkerRefusalTests.git_text
    start = read.WorkspaceReadTests.start

    def setUp(self):
        refusal.WorkerRefusalTests.setUp(self)

    def test_start_keeps_the_reason_for_a_saved_run(self):
        factory, run_id = self.start([], workspace=False)
        error = io.StringIO()
        with redirect_stderr(error), redirect_stdout(io.StringIO()):
            code = cli.main(
                ["start", "--repo", str(self.repo_root), "--run", run_id, "--workspace",
                 "--allow-model-data"],
                factory_factory=lambda *_args, **_kwargs: factory,
            )
        self.assertNotEqual(code, 0)
        diagnostic = json.loads(error.getvalue())
        self.assertEqual(diagnostic["reason_code"], "workspace_not_chosen_at_creation")
        self.assertEqual(diagnostic["run_id"], run_id)


if __name__ == "__main__":
    unittest.main()
