import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest.mock import patch

import test_workflow as run_tests
from factory.state import AutoRepairStopped
from factory import cli, issue_intake
from factory.agents import AgentRuntimeError
from factory.sources import Repository
from factory.state import STAGES, Store
from factory.workflow import Factory


RUN_ID = "0123456789abcdef0123456789abcdef"


class FixtureFactory:
    def __init__(self, state_dir):
        self.store = Store(state_dir)
        self.run_id = None
        self.calls = []
        self.issue = None
        self.issue_body = "untrusted issue body"
        self.triage_decision = "adopt"
        self.stages = {
            stage: {"status": "pending", "attempts": 0, "review": None}
            for stage in STAGES
        }
        self.checks = {
            "analyze": [
                {"id": "analysis_revision", "category": "static", "passed": True}
            ]
        }

    def new_run(self):
        self.calls.append(("new_run",))
        self.run_id = self.store.create("a" * 40)
        return self.run_id

    def preflight_snapshot_capacity(self, run_id):
        # This fake has no Git objects. Capacity behavior is covered by the
        # real-repository CLI tests below.
        if run_id != self.run_id:
            raise ValueError("Unknown fixture run")

    def bind_issue(self, run_id, reference, fixture=None):
        self.calls.append(("bind_issue", run_id, reference, fixture))
        self.issue = {
            "number": 9,
            "title": "untrusted issue title",
            "body": self.issue_body,
            "url": "https://github.com/example/repo/issues/9",
            "state": "open",
            "repository": "example/repo",
        }
        if run_id == self.run_id:
            self.store.bind_issue(run_id, self.issue)
        return self.issue

    def run_stage(self, run_id, stage):
        self.calls.append(("run_stage", run_id, stage))
        self.stages[stage] = {
            "status": "passed",
            "attempts": 1,
            "review": {"verdict": "PASS", "session_id": f"session-{stage}"},
        }
        return {"artifact_secret": "untrusted artifact body"}

    def triage_issue_intake(
        self,
        run_id,
        *,
        body_ranges=None,
        comments=None,
        hold_truncated=False,
        redecision_after_release_id=None,
    ):
        self.calls.append(("triage_issue_intake", run_id, redecision_after_release_id))

        class FixtureAgents:
            def __init__(self):
                self.sequence = 0

            def respond(self, stage, role, _instructions, _data, _schema):
                if stage != "issue_triage":
                    raise AssertionError("unexpected stage")
                self.sequence += 1
                if role == "worker":
                    response = {
                        "decision": self_outer.triage_decision,
                        "rationale": f"Fixture supports {self_outer.triage_decision}.",
                        "reasons": ["fixture evidence"],
                        "dependencies": [],
                        "estimate_minutes": 30,
                        "reconsideration": "Revisit if the fixture changes.",
                    }
                else:
                    response = {
                        "verdict": "PASS",
                        "decision": self_outer.triage_decision,
                        "rationale": "Independent fixture review passed.",
                    }
                return response, {"session_id": f"fixture-intake-{self.sequence}"}

        if self.issue is None:
            raise ValueError("issue must be bound before triage")
        if hold_truncated:
            return issue_intake.operator_truncation_hold(self.issue)
        self_outer = self
        result = issue_intake.triage_issue(
            self.issue,
            FixtureAgents(),
            body_ranges=body_ranges,
            comments=comments,
        )
        if result["decision"] == "hold":
            result["decision_id"] = "e" * 32
        return result

    def status(self, run_id):
        self.calls.append(("status", run_id))
        stop_gate = None
        for stage in STAGES:
            stage_info = self.stages[stage]
            if stage_info["status"] == "passed":
                continue
            if stage == "requirements" and self.issue is None:
                reason = "issue is not bound"
            else:
                reason = "waiting for this stage and its independent review"
            stop_gate = {
                "stage": stage,
                "status": stage_info["status"],
                "reason": reason,
            }
            break
        preview_passed = self.stages["preview"]["status"] == "passed"
        return {
            "run_id": run_id,
            "revision": "a" * 40,
            "issue": self.issue,
            "stages": self.stages,
            "stop_gate": stop_gate,
            "checks": self.checks,
            "branch": (
                {"name": "factory/" + run_id, "commit": "b" * 40}
                if preview_passed
                else None
            ),
            "preview": (
                {
                    "health_status": "healthy",
                    "recipe_digest": "d" * 64,
                    "snapshot_digest": "e" * 64,
                    "url_state": "available only while serve command is running",
                }
                if preview_passed
                else None
            ),
            "report_path": "/safe/report.md",
            "artifact": {"body": "must not be printed"},
        }

    def query(self, run_id, term):
        self.calls.append(("query", run_id, term))
        return {
            "revision": "a" * 40,
            "term": term,
            "omitted_hits": 0,
            "graph_schema_version": 2,
            "hits": [
                {
                    "node": {
                        "id": "file:src/app.py",
                        "path": "src/app.py",
                        "revision": "a" * 40,
                        "blob": "c" * 40,
                        "excerpt": "private source excerpt",
                    },
                    "edges": [
                        {
                            "id": "edge:1",
                            "kind": "imports",
                            "source": "file:src/app.py",
                            "target": "file:src/lib.py",
                            "revision": "a" * 40,
                            "evidence": {
                                "revision": "a" * 40,
                                "path": "src/app.py",
                                "line": 4,
                                "text": "private source line",
                                "provenance": {
                                    "classification": "INFERRED",
                                    "method": "python-import",
                                },
                            },
                        }
                    ],
                }
            ],
        }

    def export_graph(self, run_id):
        self.calls.append(("export_graph", run_id))
        return {
            "schema_version": 2,
            "revision": "a" * 40,
            "producer": {"kind": "deterministic_source", "operation": "build_graph"},
            "summary": {"node_count": 2, "edge_count": 1, "omitted_edges": 0},
            "nodes": [
                {
                    "id": "file:src/app.py",
                    "kind": "file",
                    "path": "src/app.py",
                    "revision": "a" * 40,
                    "blob": "c" * 40,
                    "size": 12,
                    "excerpt": "private source excerpt",
                },
                {
                    "id": "file:src/lib.py",
                    "kind": "file",
                    "path": "src/lib.py",
                    "revision": "a" * 40,
                    "blob": "d" * 40,
                    "size": 8,
                    "excerpt": "private target excerpt",
                },
            ],
            "edges": [
                {
                    "id": "edge:" + "1" * 24,
                    "kind": "imports",
                    "source": "file:src/app.py",
                    "target": "file:src/lib.py",
                    "revision": "a" * 40,
                    "evidence": {
                        "revision": "a" * 40,
                        "path": "src/app.py",
                        "line": 4,
                        "text": "private source line",
                        "provenance": {
                            "classification": "INFERRED",
                            "method": "python-import",
                        },
                    },
                }
            ],
        }

    def serve(self, run_id, port=0, ttl_seconds=3_600):
        self.calls.append(("serve", run_id, port))
        return {"status": "stopped", "url": "http://127.0.0.1:45678", "active_while_command_ran": True}


class FixtureReviewAgents:
    def __init__(self):
        self.sequence = 0

    def respond(self, stage, role, _instructions, _data, _schema):
        if role != "reviewer":
            raise AssertionError(f"Unexpected agent role: {role}")
        self.sequence += 1
        session_id = f"fixture-review-{stage}-{self.sequence}"
        return (
            {
                "verdict": "PASS",
                "evidence": ["Checked the pinned graph metadata against deterministic construction."],
                "reason_code": "none",
                "feedback_ids": [],
            },
            {
                "session_id": session_id,
                "requested_model": "fixture-model",
                "requested_effort": "max",
            },
        )


class CliTests(unittest.TestCase):
    def test_assets_materialize_parser(self):
        args = cli.build_parser().parse_args(
            ["assets", "materialize", "--repo", ".", "--run", RUN_ID, "--through", "spec"]
        )
        self.assertEqual(args.assets_command, "materialize")
        self.assertEqual(args.through, "spec")

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.state_dir = Path(self.temporary.name).resolve() / "state"
        self.factory = FixtureFactory(self.state_dir)
        self.builder_calls = []

        def builder(repo, agents, recipe=None):
            self.builder_calls.append((repo, agents.allow_model_data, recipe))
            return self.factory

        self.factory_builder = builder

    def run_cli(self, args):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch(
                "factory.cli.Repository",
                return_value=SimpleNamespace(root=Path("."), state_dir=self.state_dir),
            ),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(args, factory_factory=self.factory_builder)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_214_auto_repair_is_on_unless_opted_out(self):
        commands = (
            ["start", "--repo", "."],
            ["stage", "spec", "--repo", ".", "--run", RUN_ID],
            ["issue", "--repo", ".", "--run", RUN_ID, "--issue", "owner/repo#1"],
            ["queue", "add", "--repo", ".", "--issue", "owner/repo#1"],
        )
        for command in commands:
            with self.subTest(command=command[0]):
                consent = [] if command[0] == "queue" else ["--allow-model-data"]
                self.assertTrue(cli.build_parser().parse_args([*command, *consent]).auto_repair)
                opted_out = [*command, *consent, "--no-auto-repair"]
                self.assertFalse(cli.build_parser().parse_args(opted_out).auto_repair)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.build_parser().parse_args([*commands[1], "--allow-model-data", "--retry-reason", "auto_repair"])

    def test_214_the_opt_out_reaches_every_stage_of_stage_start_and_issue(self):
        run_stage = self.factory.run_stage
        given = []

        def recorded(run_id, stage, **kwargs):
            given.append((stage, kwargs))
            return run_stage(run_id, stage)

        self.factory.run_stage = recorded
        issue = ["--issue", "example/repo#9"]
        fixture = ["--issue-fixture", "/tmp/issue.json"]
        for command in ("stage", "start", "issue"):
            for option, expected in (([], {}), (["--no-auto-repair"], {"auto_repair": False})):
                with self.subTest(command=command, option=option):
                    if command == "stage":
                        args = ["stage", "analyze", "--repo", ".", "--run", self.factory.new_run()]
                    elif command == "start":
                        args = ["start", "--repo", ".", *issue, *fixture, "--through", "requirements"]
                    else:
                        args = ["issue", "--repo", ".", "--run", self.factory.new_run(), *issue,
                                "--through", "requirements"]
                    self.factory.stages = {
                        stage: {"status": "pending", "attempts": 0, "review": None} for stage in STAGES}
                    del given[:]
                    with patch("factory.cli._preflight_issue"):
                        code, _out, stderr = self.run_cli([*args, "--allow-model-data", *option])
                    self.assertEqual(code, 0, stderr)
                    self.assertTrue(given)
                    self.assertEqual([kwargs for _stage, kwargs in given], [expected] * len(given))

    def test_214_a_suggested_resume_command_keeps_the_opt_out(self):
        for auto_repair in (True, False):
            output = io.StringIO()
            result = {"decision": "hold", "decision_id": "e" * 32}
            with contextlib.redirect_stdout(output):
                cli._pause_for_issue_triage(
                    result, SimpleNamespace(root=Path(".")), RUN_ID, self.factory, None,
                    auto_repair=auto_repair)
            self.assertIs("--no-auto-repair" in output.getvalue(), not auto_repair)

    def test_214_an_automatic_repair_stop_shows_its_fixed_notice(self):
        def stop(*_args, **kwargs):
            self.assertEqual(kwargs, {})
            raise AutoRepairStopped("analyze", "no_progress")

        with patch.object(self.factory, "run_stage", side_effect=stop):
            code, _out, stderr = self.run_cli(
                ["stage", "analyze", "--repo", ".", "--allow-model-data"])
        self.assertEqual(code, 1)
        self.assertIn("stopped (no_progress)", stderr)

    def test_an_invalid_recipe_is_named_as_the_cause_without_its_values(self):
        recipe_path = Path(self.temporary.name) / "MARKER-recipe.json"

        def recipe(**changes):
            check = {"id": "one", "category": "static", "description": "one", "argv": ["x"], **changes}
            return {
                "version": 1, "image": "python:3.12-slim", "argv": ["x"], "port": 8000, "health_path": "/",
                "checks": [{"id": "zero", "category": "static", "description": "zero", "argv": ["x"]}, check],
            }

        cases = (
            (
                recipe(argv=["sh", "-c", "x", "MARKER\nMARKER"]),
                "checks[1].argv[3] must not contain control characters.",
            ),
            (recipe(MARKER="MARKER"), "checks[1] has missing or unexpected keys."),
            (recipe(category="MARKER"), "checks[1].category must be static, acceptance, or red_team."),
            (recipe(id="MARKER"), "checks[1].id must be unique lowercase stable text."),
            ({"MARKER": 1}, "recipe must contain exactly version, image, argv, port, health_path, and checks."),
        )
        commands = (
            ("start", "--allow-model-data"),
            ("start", "--run", RUN_ID, "--allow-model-data"),
            ("stage", "preview", "--run", RUN_ID, "--allow-model-data"),
        )
        for value, expected in cases:
            recipe_path.write_text(json.dumps(value), encoding="utf-8")
            for command in commands:
                with self.subTest(expected=expected, command=command):
                    code, stdout, stderr = self.run_cli([*command, "--repo", "/tmp/repo", "--recipe", str(recipe_path)])
                    error = json.loads(stderr)
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertEqual(error["error_type"], "RecipeError")
                    self.assertEqual(error["recipe_error"], expected)
                    self.assertNotIn("MARKER", stderr)
                    self.assertNotIn("Inspect run status", stderr)
                    if command == commands[0]:
                        self.assertEqual(error["reason_code"], "run_not_created")
                        self.assertEqual(error["next_action"], "correct_recipe_then_retry_start")
                    else:
                        self.assertEqual(error["reason_code"], "recipe_invalid")
                        self.assertNotIn("no run status exists", stderr)
                        self.assertIn("Correct the recipe file", error["next_action"])
        self.assertEqual(self.builder_calls, [])

    def test_start_reports_bounded_pre_run_repository_diagnostics(self):
        def init_repo(name, *, commit=False):
            root = Path(self.temporary.name) / name
            root.mkdir()
            subprocess.run(
                ["git", "init", "--initial-branch=main", str(root)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            )
            if commit:
                (root / "README.md").write_text("synthetic fixture\n", encoding="utf-8")
                subprocess.run(
                    ["git", "-C", str(root), "add", "README.md"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=True,
                )
                subprocess.run(
                    [
                        "git", "-C", str(root), "-c", "user.name=Fixture",
                        "-c", "user.email=fixture@example.invalid", "commit", "-m", "initial",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=True,
                )
            return root

        def start(root, *extra):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cli.main(
                    ["start", "--repo", str(root), *extra, "--allow-model-data"],
                    factory_factory=self.factory_builder,
                )
            return code, stdout.getvalue(), stderr.getvalue()

        empty = init_repo("empty-init")
        code, stdout, stderr = start(empty)
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        initial = json.loads(stderr)
        self.assertEqual(initial["error"], "initial_commit_required")
        self.assertEqual(initial["failure_class"], "initial_commit_required")
        self.assertEqual(initial["reason_code"], "initial_commit_required")
        self.assertIn("Create an initial commit", initial["next_action"])
        self.assertNotIn("run_id", initial)
        self.assertNotIn("status", initial)
        self.assertNotIn(str(empty), stderr)
        self.assertFalse((empty / ".git" / "dark-factory").exists())
        self.assertFalse((empty / "codekb").exists())

        (empty / "README.md").write_text("synthetic first commit\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(empty), "add", "README.md"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        subprocess.run(
            [
                "git", "-C", str(empty), "-c", "user.name=Fixture",
                "-c", "user.email=fixture@example.invalid", "commit", "-m", "initial",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        retry_factory = FixtureFactory(Repository(empty).state_dir)

        def retry_builder(_repo, _agents, _recipe=None):
            return retry_factory

        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            retry_code = cli.main(
                ["start", "--repo", str(empty), "--through", "graph", "--allow-model-data"],
                factory_factory=retry_builder,
            )
        self.assertEqual(retry_code, 0, stderr.getvalue())
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(json.loads(stdout.getvalue())["state"], "paused_for_issue")
        self.assertTrue(retry_factory.calls)

        non_git = Path(self.temporary.name) / "non-git"
        non_git.mkdir()
        code, _stdout, stderr = start(non_git)
        non_git_result = json.loads(stderr)
        self.assertEqual(code, 1)
        self.assertEqual(non_git_result["error"], "not_a_git_repository")
        self.assertIn("existing Git working tree", non_git_result["next_action"])
        self.assertNotIn("status", non_git_result)
        self.assertNotIn(str(non_git), stderr)

        corrupt = init_repo("corrupt-head")
        (corrupt / ".git" / "HEAD").write_text("not-a-valid-head\n", encoding="utf-8")
        code, _stdout, stderr = start(corrupt)
        corrupt_result = json.loads(stderr)
        self.assertEqual(code, 1)
        self.assertEqual(corrupt_result["error"], "corrupt_git_head")
        self.assertIn("Repair the Git HEAD", corrupt_result["next_action"])
        self.assertNotIn("status", corrupt_result)
        self.assertNotIn(str(corrupt), stderr)

        committed = init_repo("unborn-branch", commit=True)
        (committed / ".git" / "HEAD").write_text("ref: refs/heads/new-branch\n", encoding="ascii")
        code, _stdout, stderr = start(committed)
        unborn = json.loads(stderr)
        self.assertEqual(code, 1)
        self.assertEqual(unborn["error"], "unborn_branch")
        self.assertIn("Review HEAD", unborn["next_action"])
        self.assertNotIn("Create an initial commit", unborn["next_action"])
        self.assertNotIn("run_id", unborn)
        self.assertNotIn("status", unborn)

        committed = init_repo("committed-input-failure", commit=True)
        missing_recipe = Path(self.temporary.name) / "missing-recipe.json"
        code, _stdout, stderr = start(committed, "--recipe", str(missing_recipe))
        pre_run = json.loads(stderr)
        self.assertEqual(code, 1)
        self.assertEqual(pre_run["reason_code"], "run_not_created")
        self.assertIn("no run status exists", pre_run["message"])
        self.assertNotIn("Inspect run status", pre_run["message"])
        self.assertNotIn("run_id", pre_run)
        self.assertNotIn(str(missing_recipe), stderr)
        self.assertEqual(self.builder_calls, [])

        with patch.object(cli, "_factory", side_effect=AgentRuntimeError("Choose a runtime")):
            code, _stdout, stderr = start(committed)
        unavailable = json.loads(stderr)
        self.assertEqual((code, unavailable["error"], unavailable["message"]),
                         (1, "agent_runtime_unavailable", "Choose a runtime."))
        self.assertNotIn("reason_code", unavailable)

    def test_start_without_issue_runs_analysis_and_graph_then_pauses_for_issue(self):
        code, stdout, stderr = self.run_cli(
            ["start", "--repo", ".", "--allow-model-data"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        output = json.loads(stdout)
        self.assertEqual(output["run_id"], self.factory.run_id)
        self.assertEqual(output["state"], "paused_for_issue")
        self.assertEqual(output["completed_through"], "graph")
        self.assertEqual(output["paused_at"], "requirements")
        self.assertEqual(
            [call[2] for call in self.factory.calls if call[0] == "run_stage"],
            ["analyze", "graph"],
        )

    def test_start_without_issue_can_stop_after_analysis(self):
        code, stdout, stderr = self.run_cli(
            ["start", "--repo", ".", "--through", "analyze", "--allow-model-data"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        output = json.loads(stdout)
        self.assertEqual(output["state"], "paused_for_issue")
        self.assertEqual(output["completed_through"], "analyze")
        self.assertEqual(output["paused_at"], "graph")
        self.assertEqual(
            [call[2] for call in self.factory.calls if call[0] == "run_stage"],
            ["analyze"],
        )

    def test_start_without_issue_can_run_through_graph(self):
        code, stdout, stderr = self.run_cli(
            ["start", "--repo", ".", "--through", "graph", "--allow-model-data"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        output = json.loads(stdout)
        self.assertEqual(output["state"], "paused_for_issue")
        self.assertEqual(output["completed_through"], "graph")
        self.assertEqual(output["paused_at"], "requirements")
        self.assertEqual(
            [call[2] for call in self.factory.calls if call[0] == "run_stage"],
            ["analyze", "graph"],
        )

    def test_start_binds_fixture_and_runs_through_requested_stage(self):
        with patch("factory.cli._preflight_issue"):
            code, stdout, stderr = self.run_cli(
                [
                    "start",
                    "--repo",
                    ".",
                    "--issue",
                    "example/repo#9",
                    "--issue-fixture",
                    "/tmp/issue.json",
                    "--through",
                    "requirements",
                    "--allow-model-data",
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        output = json.loads(stdout)
        self.assertEqual(output["completed_through"], "requirements")
        self.assertEqual(
            [call[2] for call in self.factory.calls if call[0] == "run_stage"],
            ["analyze", "graph", "requirements"],
        )
        calls = [call[0] for call in self.factory.calls]
        self.assertLess(calls.index("triage_issue_intake"), calls.index("run_stage", calls.index("triage_issue_intake")))
        self.assertNotIn("untrusted issue body", stdout)
        self.assertNotIn("untrusted artifact body", stdout)

    def test_start_holds_before_requirements_and_prints_operator_release_path(self):
        self.factory.triage_decision = "hold"
        with patch("factory.cli._preflight_issue"):
            code, stdout, stderr = self.run_cli(
                [
                    "start",
                    "--repo",
                    ".",
                    "--issue",
                    "example/repo#9",
                    "--issue-fixture",
                    "/tmp/issue.json",
                    "--through",
                    "requirements",
                    "--allow-model-data",
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        output = json.loads(stdout)
        self.assertEqual(output["state"], "paused_for_issue_decision")
        self.assertEqual(output["issue_intake"]["decision"], "hold")
        self.assertIn("factory issue-release", output["next_step"]["release_command"])
        self.assertIn("--issue-redecision-after-release", output["next_step"]["fresh_review_command"])
        self.assertEqual(
            [call[2] for call in self.factory.calls if call[0] == "run_stage"],
            ["analyze", "graph"],
        )

    def _bound_run_for_direct_stage(self):
        run_id = self.factory.new_run()
        self.factory.bind_issue(run_id, "example/repo#9")
        self.factory.calls.clear()
        return run_id

    def test_direct_requirements_stage_triages_before_running(self):
        run_id = self._bound_run_for_direct_stage()
        code, stdout, stderr = self.run_cli(
            ["stage", "requirements", "--repo", ".", "--run", run_id, "--allow-model-data"]
        )
        self.assertEqual(code, 0, stderr)
        calls = [call[0] for call in self.factory.calls]
        self.assertIn("triage_issue_intake", calls)
        self.assertLess(calls.index("triage_issue_intake"), calls.index("run_stage"))
        self.assertEqual(
            [call[2] for call in self.factory.calls if call[0] == "run_stage"],
            ["requirements"],
        )
        self.assertNotIn("untrusted issue body", stdout)

    def test_direct_requirements_stage_does_not_run_after_hold_or_reject(self):
        for decision, state in (
            ("hold", "paused_for_issue_decision"),
            ("reject", "paused_for_issue_decision"),
        ):
            with self.subTest(decision=decision):
                self.factory.triage_decision = decision
                run_id = self._bound_run_for_direct_stage()
                code, stdout, stderr = self.run_cli(
                    ["stage", "requirements", "--repo", ".", "--run", run_id, "--allow-model-data"]
                )
                self.assertEqual(code, 0, stderr)
                output = json.loads(stdout)
                self.assertEqual(output["state"], state)
                self.assertEqual(output["issue_intake"]["decision"], decision)
                self.assertNotIn(
                    "run_stage", [call[0] for call in self.factory.calls]
                )

    def test_direct_requirements_stage_resumes_saved_clarification_without_triage(self):
        run_id = self._bound_run_for_direct_stage()
        with patch.object(
            cli.Store,
            "load",
            return_value={"clarification": {"status": "answered"}},
        ):
            code, _stdout, stderr = self.run_cli(
                ["stage", "requirements", "--repo", ".", "--run", run_id, "--allow-model-data"]
            )
        self.assertEqual(code, 0, stderr)
        calls = [call[0] for call in self.factory.calls]
        self.assertNotIn("triage_issue_intake", calls)
        self.assertEqual(
            [call[2] for call in self.factory.calls if call[0] == "run_stage"],
            ["requirements"],
        )

    def test_start_reports_long_issue_body_choice_before_triage(self):
        self.factory.issue_body = "x" * (issue_intake.MAX_SELECTED_BODY_CHARS + 500)
        with patch("factory.cli._preflight_issue"):
            code, stdout, stderr = self.run_cli(
                [
                    "start",
                    "--repo",
                    ".",
                    "--issue",
                    "example/repo#9",
                    "--issue-fixture",
                    "/tmp/issue.json",
                    "--through",
                    "requirements",
                    "--allow-model-data",
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        output = json.loads(stdout)
        intake = output["issue_intake"]
        self.assertEqual(intake["status"], "awaiting_operator_input")
        self.assertEqual(
            intake["required_operator_choice"], "additional_bounded_range_or_hold"
        )
        self.assertEqual(
            intake["provenance"]["body_length"],
            issue_intake.MAX_SELECTED_BODY_CHARS + 500,
        )
        self.assertRegex(intake["provenance"]["issue_sha256"], r"^[0-9a-f]{64}$")
        self.assertFalse(any(call[0] == "respond" for call in self.factory.calls))

    def test_start_with_issue_defaults_through_report(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        repo = SimpleNamespace(root=Path("/target/repo"), state_dir=self.state_dir)
        with (
            patch("factory.cli.Repository", return_value=repo),
            patch("factory.cli.load_recipe", return_value={"version": 1}),
            patch("factory.cli._preflight_issue"),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(
                [
                    "start",
                    "--repo",
                    ".",
                    "--issue",
                    "example/repo#9",
                    "--recipe",
                    "/tmp/recipe.json",
                    "--allow-model-data",
                ],
                factory_factory=self.factory_builder,
            )
        self.assertEqual(code, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(json.loads(stdout.getvalue())["completed_through"], "report")
        self.assertEqual(
            [call[2] for call in self.factory.calls if call[0] == "run_stage"],
            list(STAGES),
        )

    def test_start_without_issue_pauses_at_requirements_even_when_report_is_requested(self):
        code, stdout, stderr = self.run_cli(
            ["start", "--repo", ".", "--through", "report", "--allow-model-data"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        output = json.loads(stdout)
        self.assertEqual(output["state"], "paused_for_issue")
        self.assertEqual(output["completed_through"], "graph")
        self.assertEqual(output["paused_at"], "requirements")
        self.assertEqual(
            [call[2] for call in self.factory.calls if call[0] == "run_stage"],
            ["analyze", "graph"],
        )

    def test_stage_analyze_allocates_a_run_and_direct_stage_requires_run(self):
        code, stdout, _stderr = self.run_cli(
            ["stage", "analyze", "--repo", ".", "--allow-model-data"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["run_id"], self.factory.run_id)

        self.factory.calls.clear()
        with patch("factory.cli.Repository") as repository:
            code, _stdout, stderr = self.run_cli(
                ["stage", "implement", "--repo", ".", "--allow-model-data"]
            )
        self.assertEqual(code, 1)
        self.assertEqual(repository.call_count, 0)
        diagnostic = json.loads(stderr)
        self.assertEqual(diagnostic["stage"], "implement")
        self.assertEqual(self.factory.calls, [])

    def test_consent_is_required_before_factory_construction(self):
        with patch("factory.cli.Repository") as repository:
            with self.assertRaises(SystemExit):
                cli.main(["start", "--repo", "."], factory_factory=self.factory_builder)
        self.assertEqual(repository.call_count, 0)
        self.assertEqual(self.builder_calls, [])

    def test_status_and_query_whitelist_sensitive_payloads(self):
        for stage in ("analyze", "graph", "preview"):
            self.factory.stages[stage] = {
                "status": "passed",
                "attempts": 1,
                "review": {"verdict": "PASS", "session_id": f"session-{stage}"},
            }
        code, stdout, _stderr = self.run_cli(["status", "--repo", ".", "--run", RUN_ID])
        self.assertEqual(code, 0)
        status = json.loads(stdout)
        self.assertEqual(status["status"]["branch"]["name"], "factory/" + RUN_ID)
        self.assertEqual(status["status"]["commit"], "b" * 40)
        self.assertEqual(status["status"]["stop_gate"]["reason"], "issue_required")
        self.assertIs(status["status"]["checks"]["analyze"][0]["passed"], True)
        self.assertEqual(status["status"]["preview"]["health_status"], "healthy")
        self.assertNotIn("must not be printed", stdout)
        self.assertNotIn("untrusted issue body", stdout)

        code, stdout, _stderr = self.run_cli(
            ["graph", "query", "app", "--repo", ".", "--run", RUN_ID]
        )
        self.assertEqual(code, 0)
        query = json.loads(stdout)["query"]
        self.assertEqual(query["hits"][0]["edges"][0]["evidence"]["line"], 4)
        self.assertEqual(query["graph_schema_version"], 2)
        self.assertEqual(
            query["hits"][0]["edges"][0]["evidence"]["provenance"],
            {"classification": "INFERRED", "method": "python-import"},
        )
        self.assertNotIn("private source excerpt", stdout)
        self.assertNotIn("private source line", stdout)

    def test_real_cli_status_revision_context_is_read_only_and_repository_bound(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo_root = root / "source"
            repo_root.mkdir()
            (repo_root / "README.md").write_text("Local status fixture.\n", encoding="utf-8")

            def git(target: Path, *args: str) -> str:
                result = subprocess.run(
                    ["git", "-C", str(target), *args],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                    timeout=10,
                )
                self.assertEqual(
                    result.returncode,
                    0,
                    result.stderr.decode("utf-8", "replace"),
                )
                return result.stdout.decode("utf-8", "strict").strip()

            git(repo_root, "init", "--initial-branch=main")
            git(repo_root, "config", "user.email", "factory-tests@example.invalid")
            git(repo_root, "config", "user.name", "Factory Tests")
            git(repo_root, "add", "README.md")
            git(repo_root, "commit", "-m", "status fixture base")

            repo = Repository(repo_root)
            factory = Factory(repo, FixtureReviewAgents(), recipe=None)
            run_id = factory.new_run()
            factory.run_stage(run_id, "analyze")
            factory.run_stage(run_id, "graph")
            factory.store.require_operator_approval(run_id, "report")
            pinned_revision = repo.revision
            before_state = factory.store.load(run_id)
            self.assertEqual(before_state["approval_requirements"], ["report"])

            def factory_builder(target_repo, _agents, recipe_value=None):
                return Factory(target_repo, FixtureReviewAgents(), recipe_value)

            def run_status(target: Path):
                stdout = io.StringIO()
                stderr = io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    code = cli.main(
                        ["status", "--repo", str(target), "--run", run_id],
                        factory_factory=factory_builder,
                    )
                return code, stdout.getvalue(), stderr.getvalue()

            def factory_refs(target: Path) -> str:
                return git(
                    target,
                    "for-each-ref",
                    "--format=%(refname)",
                    "refs/heads/factory/",
                )

            refs_before = factory_refs(repo_root)
            self.assertEqual(refs_before, "")

            code, stdout, stderr = run_status(repo_root)
            self.assertEqual(code, 0, stderr)
            status = json.loads(stdout)["status"]
            self.assertEqual(status["revision"], pinned_revision)
            self.assertEqual(
                status["revision_context"],
                {
                    "worktree_head": pinned_revision,
                    "comparison": "same",
                    "uncommitted_changes_included": False,
                },
            )
            self.assertEqual(status["stop_gate"]["reason"], "issue_required")
            self.assertEqual(status["issue"], None)
            self.assertEqual(
                status["stages"]["report"]["operator_approval"]["status"], "pending"
            )

            dirty_marker = "UNCOMMITTED_FIXTURE_ONLY"
            (repo_root / "README.md").write_text(dirty_marker, encoding="utf-8")
            code, dirty_stdout, stderr = run_status(repo_root)
            self.assertEqual(code, 0, stderr)
            dirty_status = json.loads(dirty_stdout)["status"]
            self.assertEqual(dirty_status["revision_context"]["comparison"], "same")
            self.assertFalse(dirty_status["revision_context"]["uncommitted_changes_included"])
            self.assertNotIn(dirty_marker, dirty_stdout)
            self.assertEqual(factory.store.load(run_id), before_state)
            self.assertEqual(factory_refs(repo_root), refs_before)

            (repo_root / "head-moved.txt").write_text("Committed fixture only.\n", encoding="utf-8")
            git(repo_root, "add", "head-moved.txt")
            git(repo_root, "commit", "-m", "move fixture HEAD")
            moved_head = git(repo_root, "rev-parse", "HEAD")
            self.assertNotEqual(moved_head, pinned_revision)
            code, moved_stdout, stderr = run_status(repo_root)
            self.assertEqual(code, 0, stderr)
            moved_status = json.loads(moved_stdout)["status"]
            self.assertEqual(moved_status["revision"], pinned_revision)
            self.assertEqual(
                moved_status["revision_context"],
                {
                    "worktree_head": moved_head,
                    "comparison": "different",
                    "uncommitted_changes_included": False,
                },
            )
            self.assertEqual(moved_status["stop_gate"]["reason"], "issue_required")
            self.assertEqual(factory.store.load(run_id), before_state)
            self.assertEqual(factory_refs(repo_root), refs_before)

            other_root = root / "other"
            other_root.mkdir()
            (other_root / "README.md").write_text("Separate repository.\n", encoding="utf-8")
            git(other_root, "init", "--initial-branch=main")
            git(other_root, "config", "user.email", "factory-tests@example.invalid")
            git(other_root, "config", "user.name", "Factory Tests")
            git(other_root, "add", "README.md")
            git(other_root, "commit", "-m", "separate fixture")
            other_state_dir = Repository(other_root).state_dir
            self.assertFalse(other_state_dir.exists())
            code, foreign_stdout, foreign_stderr = run_status(other_root)
            self.assertEqual(code, 1)
            self.assertEqual(foreign_stdout, "")
            self.assertEqual(json.loads(foreign_stderr)["error"], "operation_failed")
            self.assertFalse(other_state_dir.exists())
            self.assertEqual(factory.store.load(run_id), before_state)
            self.assertEqual(factory_refs(repo_root), refs_before)

    def test_graph_export_emits_stable_metadata_without_excerpts_or_evidence_text(self):
        cwd = Path.cwd()
        code, stdout, stderr = self.run_cli(
            ["graph", "export", "--repo", ".", "--run", RUN_ID]
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(Path.cwd(), cwd)
        exported = json.loads(stdout)
        self.assertEqual(
            set(exported),
            {"schema_version", "graph_schema_version", "run_id", "revision", "summary", "nodes", "edges"},
        )
        self.assertEqual(exported["schema_version"], 1)
        self.assertEqual(exported["graph_schema_version"], 2)
        self.assertEqual(exported["run_id"], RUN_ID)
        self.assertEqual(exported["summary"], {"node_count": 2, "edge_count": 1, "omitted_edges": 0})
        self.assertEqual(exported["nodes"][0]["path"], "src/app.py")
        self.assertEqual(
            exported["edges"][0]["evidence"],
            {
                "revision": "a" * 40,
                "path": "src/app.py",
                "line": 4,
                "provenance": {"classification": "INFERRED", "method": "python-import"},
            },
        )
        self.assertNotIn("excerpt", stdout)
        self.assertNotIn("private source excerpt", stdout)
        self.assertNotIn("private source line", stdout)
        self.assertIn(("export_graph", RUN_ID), self.factory.calls)

    def test_graph_export_rejects_malformed_endpoints_before_emitting_output(self):
        malformed = self.factory.export_graph(RUN_ID)
        malformed["edges"][0]["source"] = ["file:src/app.py"]
        with patch.object(self.factory, "export_graph", return_value=malformed):
            code, stdout, stderr = self.run_cli(
                ["graph", "export", "--repo", ".", "--run", RUN_ID]
            )
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertEqual(json.loads(stderr)["error"], "operation_failed")

    def test_failed_operation_names_a_preview_container_that_was_left_behind(self):
        cause = ValueError("private detail")
        cause.preview_leftover = {"container": "factory-preview-left", "status": "failed", "extra": "x"}
        error = RuntimeError("private detail")
        error.__cause__ = cause
        for raised, expected in ((error, {"container": "factory-preview-left", "status": "failed"}),
                                 (RuntimeError("private detail"), None)):
            with patch.object(self.factory, "export_graph", side_effect=raised):
                code, _stdout, stderr = self.run_cli(["graph", "export", "--repo", ".", "--run", RUN_ID])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(stderr).get("preview_leftover"), expected)
            self.assertNotIn("private detail", stderr)

    def test_graph_export_rejects_duplicate_edges_and_unsupported_schema(self):
        duplicate = self.factory.export_graph(RUN_ID)
        duplicate["edges"].append(dict(duplicate["edges"][0]))
        duplicate["summary"]["edge_count"] = 2
        with self.assertRaisesRegex(ValueError, "invalid graph edge"):
            cli._safe_graph_export(duplicate, RUN_ID)

        unsupported = self.factory.export_graph(RUN_ID)
        unsupported["schema_version"] = 99
        with self.assertRaisesRegex(ValueError, "unsupported graph schema"):
            cli._safe_graph_export(unsupported, RUN_ID)

    def test_graph_export_and_query_accept_the_full_import_version(self):
        graph = self.factory.export_graph(RUN_ID)
        version = cli.sources.GRAPH_FULL_IMPORT_SCHEMA_VERSION
        query = cli._safe_query({
            "graph_schema_version": version,
            "hits": [{"node": {"path": "src/app.py"}, "edges": graph["edges"]}],
        })
        self.assertEqual(query["graph_schema_version"], version)
        self.assertEqual(
            query["hits"][0]["edges"][0]["evidence"]["provenance"]["method"], "python-import"
        )

    def test_graph_export_preserves_legacy_version_without_inventing_provenance(self):
        legacy = self.factory.export_graph(RUN_ID)
        legacy.pop("schema_version")
        for edge in legacy["edges"]:
            edge["evidence"].pop("provenance")
        with patch.object(self.factory, "export_graph", return_value=legacy):
            code, stdout, stderr = self.run_cli(
                ["graph", "export", "--repo", ".", "--run", RUN_ID]
            )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        value = json.loads(stdout)
        self.assertEqual(value["graph_schema_version"], 1)
        self.assertNotIn("provenance", value["edges"][0]["evidence"])

    def test_graph_export_cli_uses_real_approved_fake_model_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo_root = Path(temporary) / "repo"
            repo_root.mkdir()
            (repo_root / "app.py").write_text("import lib\n", encoding="utf-8")
            (repo_root / "lib.py").write_text("VALUE = 1\n", encoding="utf-8")
            (repo_root / "README.md").write_text(
                "[Guide](docs/guide.md)\n\n[[docs/guide.md]]\n[[guide]]\n", encoding="utf-8"
            )
            (repo_root / "docs").mkdir()
            (repo_root / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")

            def git(*args):
                result = subprocess.run(
                    ["git", "-C", str(repo_root), *args],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
                return result.stdout.decode("utf-8", "strict").strip()

            git("init", "--initial-branch=main")
            git("config", "user.email", "factory-tests@example.invalid")
            git("config", "user.name", "Factory Tests")
            git("add", "app.py", "lib.py", "README.md", "docs/guide.md")
            git("commit", "-m", "approved graph fixture")

            repo = Repository(repo_root)
            factory = Factory(repo, FixtureReviewAgents(), recipe=None)
            run_id = factory.new_run()
            factory.run_stage(run_id, "analyze")
            factory.run_stage(run_id, "graph")
            cwd = Path.cwd()

            def run_command(arguments):
                stdout = io.StringIO()
                stderr = io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    code = cli.main(
                        arguments,
                        factory_factory=lambda _repo, _agents, _recipe: factory,
                    )
                return code, stdout.getvalue(), stderr.getvalue()

            export_code, export_stdout, export_stderr = run_command(
                ["graph", "export", "--repo", str(repo_root), "--run", run_id]
            )
            self.assertEqual(export_code, 0, export_stderr)
            exported = json.loads(export_stdout)
            self.assertEqual(exported["graph_schema_version"], cli.sources.GRAPH_SCHEMA_VERSION)
            self.assertEqual(exported["revision"], repo.revision)
            self.assertIn("symbol_graph", exported)
            self.assertTrue(exported["symbol_graph"]["nodes"])
            self.assertTrue(exported["edges"])
            self.assertTrue(
                any(
                    edge["evidence"]["provenance"]["method"] == "markdown-link"
                    for edge in exported["edges"]
                )
            )
            self.assertTrue(
                any(
                    edge["evidence"]["provenance"]["method"] == "markdown-wiki-path"
                    for edge in exported["edges"]
                )
            )
            self.assertTrue(
                any(
                    edge["evidence"]["provenance"]["method"] == "markdown-wiki-resolution"
                    for edge in exported["edges"]
                )
            )
            self.assertNotIn("Guide](docs/guide.md)", export_stdout)
            self.assertNotIn("import lib", export_stdout)
            repeated_code, repeated_stdout, repeated_stderr = run_command(
                ["graph", "export", "--repo", str(repo_root), "--run", run_id]
            )
            self.assertEqual(repeated_code, 0, repeated_stderr)
            self.assertEqual(repeated_stdout, export_stdout)

            query_code, query_stdout, query_stderr = run_command(
                ["graph", "query", "app.py", "--repo", str(repo_root), "--run", run_id]
            )
            self.assertEqual(query_code, 0, query_stderr)
            query = json.loads(query_stdout)["query"]
            self.assertEqual(query["graph_schema_version"], cli.sources.GRAPH_SCHEMA_VERSION)
            self.assertEqual(
                query["hits"][0]["edges"][0]["evidence"]["provenance"]["method"],
                "python-import",
            )
            self.assertNotIn("import lib", query_stdout)
            self.assertEqual(Path.cwd(), cwd)

    def test_missing_graph_export_does_not_create_state_in_fresh_repository(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo_root = Path(temporary) / "repo"
            repo_root.mkdir()
            (repo_root / "README.md").write_text("Fresh repository.\n", encoding="utf-8")

            def git(*args):
                result = subprocess.run(
                    ["git", "-C", str(repo_root), *args],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
                return result.stdout.decode("utf-8", "strict").strip()

            git("init", "--initial-branch=main")
            git("config", "user.email", "factory-tests@example.invalid")
            git("config", "user.name", "Factory Tests")
            git("add", "README.md")
            git("commit", "-m", "fresh repository")

            repo = Repository(repo_root)
            self.assertFalse(repo.state_dir.exists())
            factories = []

            def factory_builder(target_repo, _agents, _recipe):
                factory = Factory(target_repo, FixtureReviewAgents(), recipe=None)
                factories.append(factory)
                return factory

            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cli.main(
                    ["graph", "export", "--repo", str(repo_root), "--run", RUN_ID],
                    factory_factory=factory_builder,
                )

            self.assertEqual(code, 1)
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(json.loads(stderr.getvalue())["error"], "operation_failed")
            self.assertEqual(len(factories), 1)
            self.assertFalse(repo.state_dir.exists())

    def test_stage_result_includes_safe_review_and_exact_check_result(self):
        code, stdout, _stderr = self.run_cli(
            ["stage", "analyze", "--repo", ".", "--allow-model-data"]
        )
        self.assertEqual(code, 0)
        result = json.loads(stdout)["result"]
        self.assertEqual(result["review"]["verdict"], "PASS")
        self.assertEqual(result["review"]["session_id"], "session-analyze")
        self.assertIs(result["checks"][0]["passed"], True)
        self.assertNotIn("untrusted artifact body", stdout)

    def test_status_projects_bounded_retry_feedback_and_failed_check_ids(self):
        self.factory.stages["implement"] = {
            "status": "blocked",
            "attempts": 2,
            "review": {
                "verdict": "BLOCK",
                "session_id": "session-implement",
                "reason_code": "failed_check",
                "feedback_ids": ["review:lint", "free text with spaces", "x" * 65],
                "reason": "must never be emitted: API_KEY=secret",
            },
        }
        self.factory.checks["implement"] = [
            {"id": "check:ruff", "category": "static", "passed": False},
            {"id": "untrusted check name", "category": "static", "passed": False},
        ]

        code, stdout, _stderr = self.run_cli(["status", "--repo", ".", "--run", RUN_ID])

        self.assertEqual(code, 0)
        review = json.loads(stdout)["status"]["stages"]["implement"]["review"]
        self.assertEqual(review["reason_code"], "failed_check")
        self.assertEqual(review["feedback_ids"], ["review:lint"])
        self.assertEqual(review["failed_check_ids"], ["check:ruff"])
        self.assertNotIn("API_KEY", stdout)
        self.assertNotIn("free text with spaces", stdout)
        self.assertNotIn("untrusted check name", stdout)
        self.factory.stages["implement"]["review"]["reason_code"] = "unknown reason with secrets"
        code, stdout, _stderr = self.run_cli(["status", "--repo", ".", "--run", RUN_ID])
        self.assertEqual(code, 0)
        review = json.loads(stdout)["status"]["stages"]["implement"]["review"]
        self.assertNotIn("reason_code", review)

    def test_status_whitelists_acceptance_mapping_and_stop_recovery_guidance(self):
        valid_mapping = {
            "status": "proposed",
            "approval": "not_approved",
            "mapping_status": "evaluated",
            "plan_status": "bound",
            "attempt": 1,
            "artifact_sha256": "a" * 64,
            "projection_sha256": "b" * 64,
            "recipe_digest": "c" * 64,
            "plan_sha256": "d" * 64,
            "acceptance_check_ids": ["acceptance-visible"],
            "requirements": [
                {
                    "requirement_id": "REQ-001",
                    "criterion_id": "AC-001",
                    "check_ids": ["acceptance-visible"],
                }
            ],
            "unmapped_requirement_ids": [],
            "unmapped_criterion_ids": [],
            "raw_task_text": "PRIVATE TASK TEXT",
            "command": "PRIVATE COMMAND",
        }
        projected = cli._safe_status(
            {
                "acceptance_mapping": valid_mapping,
                "stop_gate": {
                    "stage": "spec",
                    "status": "blocked",
                    "reason": "spec_review_blocked",
                    "raw_reason": "PRIVATE REASON",
                },
            }
        )
        mapping = projected["acceptance_mapping"]
        self.assertEqual(mapping["status"], "proposed")
        self.assertEqual(mapping["approval"], "not_approved")
        self.assertNotIn("raw_task_text", mapping)
        self.assertNotIn("command", mapping)
        self.assertEqual(projected["stop_gate"]["reason"], "spec_review_blocked")
        self.assertIn("next_action", projected["stop_gate"])
        self.assertNotIn("PRIVATE", str(projected))
        self.assertNotIn("factory ", projected["stop_gate"]["next_action"])
        self.assertNotIn("--", projected["stop_gate"]["next_action"])

        unknown_revision = cli._safe_status(
            {"revision": "a" * 40, "worktree_head": "not-an-object-id"}
        )
        self.assertEqual(unknown_revision["revision"], "a" * 40)
        self.assertEqual(
            unknown_revision["revision_context"],
            {
                "worktree_head": None,
                "comparison": "unknown",
                "uncommitted_changes_included": False,
            },
        )

        invalid = dict(valid_mapping)
        invalid["requirements"] = [
            {
                "requirement_id": "REQ-001",
                "criterion_id": "AC-001",
                "check_ids": ["not-issued"],
            }
        ]
        malformed = cli._safe_status(
            {
                "acceptance_mapping": invalid,
                "stop_gate": {"stage": "verify", "status": "failed", "reason": "secret"},
            }
        )
        self.assertNotIn("acceptance_mapping", malformed)
        self.assertEqual(malformed["stop_gate"]["reason"], "gate_blocked")
        self.assertIn("next_action", malformed["stop_gate"])

        malformed_reason = dict(valid_mapping, reason={"private": "unexpected"})
        reason_status = cli._safe_status({"acceptance_mapping": malformed_reason})
        self.assertIn("acceptance_mapping", reason_status)
        self.assertNotIn("reason", reason_status["acceptance_mapping"])
        self.assertNotIn("unexpected", str(reason_status))

        for reason in (
            "verification_candidate_revision_required",
            "verification_retry_environment",
            "verification_unknown",
            "verification_interrupted",
            "stage_failed",
            "stage_interrupted",
        ):
            with self.subTest(reason=reason):
                result = cli._safe_status(
                    {
                        "stop_gate": {
                            "stage": "verify",
                            "status": "failed",
                            "reason": reason,
                        }
                    }
                )
                self.assertEqual(result["stop_gate"]["reason"], reason)
                self.assertTrue(result["stop_gate"]["next_action"])
                self.assertNotIn("factory ", result["stop_gate"]["next_action"])
                if reason == "verification_candidate_revision_required":
                    self.assertIn("--recover-from <RUN_ID>", result["stop_gate"]["next_action"])
                    self.assertIn("--allow-model-data", result["stop_gate"]["next_action"])
                elif reason == "verification_retry_environment":
                    self.assertIn("attempt count and history are incomplete", result["stop_gate"]["next_action"])
                    self.assertIn("do not retry this run", result["stop_gate"]["next_action"])
                    self.assertNotIn("--run", result["stop_gate"]["next_action"])
                    self.assertNotIn("--allow-model-data", result["stop_gate"]["next_action"])

        legacy_interrupted = cli._safe_status(
            {
                "run_id": RUN_ID,
                "stages": {
                    "verify": {"status": "interrupted", "attempts": 1},
                },
            }
        )
        self.assertEqual(
            legacy_interrupted["stop_gate"]["reason"], "verification_interrupted"
        )
        self.assertIn("attempt count and history are incomplete", legacy_interrupted["stop_gate"]["next_action"])
        self.assertIn("do not retry this run", legacy_interrupted["stop_gate"]["next_action"])
        self.assertIn(
            "confirm the prior process has stopped",
            legacy_interrupted["stop_gate"]["next_action"].lower(),
        )
        self.assertNotIn("--", legacy_interrupted["stop_gate"]["next_action"])

        legacy_failed = cli._safe_status(
            {
                "run_id": RUN_ID,
                "stages": {
                    "implement": {"status": "failed", "attempts": 1},
                },
            }
        )
        self.assertEqual(legacy_failed["stop_gate"]["reason"], "stage_failed")
        self.assertIn("attempt count and history are incomplete", legacy_failed["stop_gate"]["next_action"])
        self.assertIn("do not retry this run", legacy_failed["stop_gate"]["next_action"])

        retryable_verification = cli._safe_status(
            {
                "stop_gate": {
                    "stage": "verify",
                    "status": "failed",
                    "reason": "verification_retry_environment",
                },
                "stages": {
                    "verify": {
                        "status": "failed",
                        "attempts": 1,
                        "history": [{"attempt": 1, "status": "failed"}],
                    }
                },
            }
        )
        self.assertIn("--run <RUN_ID>", retryable_verification["stop_gate"]["next_action"])
        self.assertIn("--allow-model-data", retryable_verification["stop_gate"]["next_action"])

        retryable_interruption = cli._safe_status(
            {
                "stop_gate": {
                    "stage": "implement",
                    "status": "interrupted",
                    "reason": "stage_interrupted",
                },
                "stages": {
                    "implement": {
                        "status": "interrupted",
                        "attempts": 1,
                        "history": [{"attempt": 1, "status": "interrupted"}],
                    }
                },
            }
        )
        self.assertIn(
            "confirm the prior process has stopped",
            retryable_interruption["stop_gate"]["next_action"],
        )

        retryable_failure = cli._safe_status(
            {
                "stages": {
                    "implement": {
                        "status": "failed",
                        "attempts": 1,
                        "history": [{"attempt": 1, "status": "failed"}],
                    }
                }
            }
        )
        self.assertIn("correct the cause", retryable_failure["stop_gate"]["next_action"])

        limited_history = [
            {"attempt": number, "status": "failed"}
            for number in range(1, cli.MAX_STAGE_ATTEMPTS + 1)
        ]
        limited = cli._safe_status(
            {
                "stages": {
                    "implement": {
                        "status": "failed",
                        "attempts": cli.MAX_STAGE_ATTEMPTS,
                        "history": limited_history,
                    }
                }
            }
        )
        self.assertIn("attempt limit", limited["stop_gate"]["next_action"])
        self.assertIn("do not retry this stage in the current run", limited["stop_gate"]["next_action"])
        self.assertNotIn("--run", limited["stop_gate"]["next_action"])

    def test_status_keeps_preview_block_guidance_after_a_later_failure_or_interrupt(self):
        later = (
            ("failed", {"failure_class": "model_timeout"}),
            ("failed", {"failure_class": "preview_start_failed"}),
            ("interrupted", {"interruption_reason": "keyboard_interrupt"}),
        )
        sources = (("reviewer_only", "BLOCK", "PASS", "no check failed"),
                   ("deterministic_only", "PASS", "BLOCK", "environment_recovered"))
        for source, reviewer, checks, expected in sources:
            for status, extra in later:
                with self.subTest(source=source, status=status, **extra):
                    shown = cli._safe_status({
                        "stages": {"preview": {"status": status, "attempts": 2, "history": [
                            {"attempt": 1, "status": "blocked", "reviewer_verdict": reviewer,
                             "checks_verdict": checks, "stop_source": source},
                            {"attempt": 2, "status": status, **extra},
                        ]}},
                    })
                    action = shown["stop_gate"]["next_action"]
                    self.assertIn(expected, action)
                    self.assertIn("start a new run", action.lower())
                    self.assertNotIn("correct the cause, then", action)
                    self.assertEqual(
                        "confirm the prior process has stopped" in action.lower(), status == "interrupted"
                    )
                    self.assertEqual(cli._safe_status(shown)["stop_gate"], shown["stop_gate"])

    def test_status_keeps_preview_block_guidance_when_a_later_attempt_loses_its_lease(self):
        shown = cli._safe_status({
            "stages": {"preview": {"status": "running", "attempts": 2, "history": [
                {"attempt": 1, "status": "blocked", "reviewer_verdict": "BLOCK",
                 "checks_verdict": "PASS", "stop_source": "reviewer_only"},
                {"attempt": 2, "status": "running"},
            ]}},
            "stop_gate": {"stage": "preview", "status": "running", "reason": "stage_lease_expired"},
        })
        action = shown["stop_gate"]["next_action"]
        self.assertIn("confirm the prior process has stopped", action.lower())
        self.assertIn("start a new run", action.lower())
        self.assertNotIn("explicitly rerun this stage", action)
        self.assertEqual(cli._safe_status(shown)["stop_gate"], shown["stop_gate"])

    def test_status_distinguishes_evidence_timeout_and_interruption_with_remaining_attempts(self):
        mismatch = cli._safe_status(
            {
                "run_id": RUN_ID,
                "stop_gate": {
                    "stage": "requirements",
                    "status": "failed",
                    "reason": "stage_failed",
                },
                "stages": {
                    "requirements": {
                        "status": "failed",
                        "attempts": 1,
                        "history": [
                            {
                                "attempt": 1,
                                "status": "failed",
                                "failure_class": "requirement_evidence_path_mismatch",
                                "raw_path": "/private/fixture/source.md",
                            }
                        ],
                    }
                },
            }
        )
        mismatch_gate = mismatch["stop_gate"]
        self.assertEqual(mismatch_gate["failure_class"], "requirement_evidence_path_mismatch")
        self.assertEqual(mismatch_gate["guidance_code"], "requirement_evidence_path_mismatch")
        self.assertEqual(mismatch_gate["attempt_disposition"], "retryable")
        self.assertEqual(mismatch_gate["attempts_used"], 1)
        self.assertEqual(mismatch_gate["attempts_remaining"], 2)
        self.assertIn("do not resend", mismatch_gate["next_action"])
        self.assertNotIn("/private/fixture/source.md", str(mismatch))

        timeout_history = [
            {"attempt": number, "status": "failed", "failure_class": "model_timeout"}
            for number in range(1, cli.MAX_STAGE_ATTEMPTS + 1)
        ]
        timeout = cli._safe_status(
            {
                "run_id": RUN_ID,
                "stop_gate": {"stage": "requirements", "status": "failed", "reason": "stage_failed"},
                "stages": {
                    "requirements": {
                        "status": "failed",
                        "attempts": cli.MAX_STAGE_ATTEMPTS,
                        "history": timeout_history,
                    }
                },
            }
        )
        timeout_gate = timeout["stop_gate"]
        self.assertEqual(timeout_gate["failure_class"], "model_timeout")
        self.assertEqual(timeout_gate["guidance_code"], "model_timeout")
        self.assertEqual(timeout_gate["attempt_disposition"], "limit")
        self.assertEqual(timeout_gate["attempts_used"], 3)
        self.assertEqual(timeout_gate["attempts_remaining"], 0)
        self.assertIn("3-attempt limit", timeout_gate["next_action"])
        self.assertIn("do not retry this stage in the current run", timeout_gate["next_action"])
        self.assertIn("--agent-timeout requirements:worker=SECONDS", timeout_gate["next_action"])

        interrupted_history = [
            {"attempt": 1, "status": "failed", "failure_class": "model_timeout"},
            {"attempt": 2, "status": "failed", "failure_class": "model_timeout", "lease_renewal_failures": True},
            {
                "attempt": 3,
                "status": "interrupted",
                "lease_renewal_failures": 2,
                "interruption_reason": "keyboard_interrupt",
            },
        ]
        interrupted = cli._safe_status(
            {
                "run_id": RUN_ID,
                "stop_gate": {
                    "stage": "requirements",
                    "status": "interrupted",
                    "reason": "stage_interrupted",
                },
                "stages": {
                    "requirements": {
                        "status": "interrupted",
                        "attempts": cli.MAX_STAGE_ATTEMPTS,
                        "history": interrupted_history,
                    }
                },
            }
        )
        self.assertEqual(
            [item.get("lease_renewal_failures") for item in interrupted["stages"]["requirements"]["history"]],
            [None, None, 2],
        )
        interrupted_gate = interrupted["stop_gate"]
        self.assertEqual(interrupted_gate["guidance_code"], "stage_interrupted")
        self.assertEqual(interrupted_gate["interruption_reason"], "keyboard_interrupt")
        self.assertEqual(interrupted_gate["attempt_disposition"], "limit")
        self.assertEqual(interrupted_gate["attempts_remaining"], 0)
        self.assertIn("confirm the prior process has stopped", interrupted_gate["next_action"].lower())
        self.assertIn("do not retry this stage in the current run", interrupted_gate["next_action"])

    def test_serve_emits_json_lifecycle_status(self):
        with patch("factory.cli.load_recipe", return_value={"version": 1}):
            code, stdout, _stderr = self.run_cli(
                [
                    "serve",
                    "--repo",
                    ".",
                    "--run",
                    RUN_ID,
                    "--recipe",
                    "/tmp/recipe.json",
                    "--port",
                    "1234",
                ]
            )
        self.assertEqual(code, 0)
        value = json.loads(stdout)
        self.assertEqual(value["result"]["status"], "stopped")
        self.assertEqual(value["result"]["url"], "http://127.0.0.1:45678")

    def test_serve_fails_and_names_the_container_when_cleanup_failed(self):
        result = {
            "status": "cleanup_failed", "url": None, "active_while_command_ran": True, "cleanup_status": "unknown",
            "preview_leftover": {"container": "factory-preview-left", "status": "unknown", "extra": "x"},
        }
        with patch("factory.cli.load_recipe", return_value={"version": 1}), patch.object(
            self.factory, "serve", return_value=result
        ):
            code, stdout, _stderr = self.run_cli(
                ["serve", "--repo", ".", "--run", RUN_ID, "--recipe", "/tmp/recipe.json"]
            )
        self.assertEqual(code, 1)
        value = json.loads(stdout)["result"]
        self.assertEqual(value["status"], "cleanup_failed")
        self.assertEqual(value["preview_leftover"], {"container": "factory-preview-left", "status": "unknown"})

    def test_interrupt_keeps_its_exit_code_when_standard_error_is_gone(self):
        code = (
            "from unittest.mock import patch\n"
            "from factory import cli\n"
            "error = SystemExit(129)\n"
            "error.preview_leftover = {'container': 'factory-preview-left', 'status': 'unknown'}\n"
            "with patch('factory.cli._dispatch', side_effect=error):\n"
            "    cli.main(['status', '--repo', '.', '--run', 'a' * 32])\n"
        )
        environment = dict(os.environ, PYTHONPATH=str(Path(cli.__file__).parents[1]))
        for closed in (False, True):
            with self.subTest(closed=closed):
                reader, writer = os.pipe()
                if closed:
                    os.close(reader)
                result = subprocess.run([sys.executable, "-c", code], stderr=writer, env=environment, check=False)
                os.close(writer)
                self.assertEqual(result.returncode, 129)
                if not closed:
                    self.assertIn(b"factory-preview-left", os.read(reader, 4096))
                    os.close(reader)
        if os.name != "nt":
            # Started without standard error, Factory reports on standard output.
            result = subprocess.run(
                ["sh", "-c", 'exec "$@" 2>&-', "sh", sys.executable, "-c", code],
                stdout=subprocess.PIPE, env=environment, check=False,
            )
            self.assertEqual(result.returncode, 129)
            self.assertIn(b"factory-preview-left", result.stdout)

    def test_self_host_identity_reports_runner_and_safe_python_context(self):
        fingerprint = "a" * 64
        python_context = {
            "python_implementation": "cpython",
            "python_version": "3.14.2",
            "isolated": True,
            "no_site": True,
            "dont_write_bytecode": True,
            "import_path_sha256": "b" * 64,
        }
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch("factory.self_host.is_isolated_runner", return_value=True),
            patch("factory.self_host.runner_sha256", return_value=fingerprint),
            patch("factory.self_host.runner_environment_summary", return_value=python_context),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(["self-host", "identity"])
        self.assertEqual(code, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(
            json.loads(stdout.getvalue()),
            {"runner_sha256": fingerprint, "python": python_context},
        )
        self.assertNotIn("/Users/", stdout.getvalue())

    def test_scoped_cli_passes_grant_by_keyword_and_keeps_recipe_consent(self):
        repo = SimpleNamespace(root=Path("/target/repo"), revision="a" * 40)
        recipe_value = {"normalized": "fixture"}
        grant = SimpleNamespace(
            check=lambda target, revision: self.assertEqual((target, revision), (repo, repo.revision)),
        )
        builder_calls = []

        def builder(target, agents, recipe, *, self_host):
            builder_calls.append((target, agents.allow_model_data, recipe, self_host))
            return self.factory

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch("factory.self_host.is_isolated_runner", return_value=True),
            patch("factory.cli.Repository", return_value=repo),
            patch("factory.cli.load_recipe", return_value=recipe_value),
            patch("factory.self_host.load_grant", return_value=grant),
            patch("factory.workflow.validate_self_host_recipe"),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(
                [
                    "start",
                    "--repo",
                    "/target/repo",
                    "--self-host-grant",
                    "/tmp/grant.json",
                    "--recipe",
                    "/tmp/recipe.json",
                    "--allow-model-data",
                ],
                factory_factory=builder,
            )
        self.assertEqual(code, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(len(builder_calls), 1)
        self.assertEqual(builder_calls[0], (repo, True, recipe_value, grant))
        self.assertEqual(
            [call[2] for call in self.factory.calls if call[0] == "run_stage"],
            ["analyze", "graph"],
        )

    def test_scoped_issue_content_mismatch_is_rejected_before_factory_construction(self):
        repo = SimpleNamespace(root=Path("/target/repo"), revision="a" * 40)
        issue = {
            "number": 9,
            "title": "Approved title",
            "body": "Changed issue body",
            "url": "https://github.com/example/repo/issues/9",
            "state": "open",
            "repository": "example/repo",
        }
        grant = SimpleNamespace(
            check=lambda _target, _revision: None,
            base_revision=repo.revision,
            issue="example/repo#9",
            issue_sha256="0" * 64,
        )
        builder_calls = []
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch("factory.self_host.is_isolated_runner", return_value=True),
            patch("factory.cli.Repository", return_value=repo),
            patch("factory.cli.load_recipe", return_value={"normalized": "fixture"}),
            patch("factory.self_host.load_grant", return_value=grant),
            patch("factory.workflow.validate_self_host_recipe"),
            patch("factory.cli.sources.read_issue", return_value=issue),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(
                [
                    "issue",
                    "--repo",
                    "/target/repo",
                    "--run",
                    RUN_ID,
                    "--issue",
                    "example/repo#9",
                    "--self-host-grant",
                    "/tmp/grant.json",
                    "--recipe",
                    "/tmp/recipe.json",
                ],
                factory_factory=lambda *_args, **_kwargs: builder_calls.append("called"),
            )
        self.assertEqual(code, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(builder_calls, [])
        self.assertNotIn("Changed issue body", stderr.getvalue())

    def test_self_host_receipt_projection_drops_paths_and_requires_passing_checks(self):
        evidence = {
            "schema_version": 1,
            "run_id": RUN_ID,
            "base_revision": "a" * 40,
            "commit": "b" * 40,
            "tree": "c" * 40,
            "delta_sha256": "d" * 64,
            "scope_sha256": "e" * 64,
            "issue_sha256": "f" * 64,
            "recipe_sha256": "1" * 64,
            "snapshot_sha256": "2" * 64,
            "runner_sha256": "3" * 64,
            "image_id": "sha256:" + "4" * 64,
            "verify_checks": [{"id": "test:html-structure", "passed": True}],
            "grant_path": "/tmp/secret-grant.json",
            "paths": ["plugins/factory/factory/workflow.py"],
        }
        projected = cli._safe_self_host_receipt(evidence)
        self.assertNotIn("grant_path", projected)
        self.assertNotIn("paths", projected)
        self.assertEqual(projected["verify_checks"], [{"id": "test:html-structure", "passed": True}])
        evidence["verify_checks"][0]["passed"] = False
        with self.assertRaisesRegex(ValueError, "verification checks"):
            cli._safe_self_host_receipt(evidence)

    def test_issue_can_bind_without_model_consent_and_resume_requires_it(self):
        with patch("factory.cli._preflight_issue"):
            code, stdout, stderr = self.run_cli(
                ["issue", "--repo", ".", "--run", RUN_ID, "--issue", "example/repo#9"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(json.loads(stdout)["state"], "issue_bound")
        self.assertFalse(self.builder_calls[-1][1])
        self.assertFalse(any(call[0] == "run_stage" for call in self.factory.calls))

        self.factory.calls.clear()
        self.builder_calls.clear()
        with patch("factory.cli._preflight_issue"):
            code, _stdout, stderr = self.run_cli(
                [
                    "issue",
                    "--repo",
                    ".",
                    "--run",
                    RUN_ID,
                    "--issue",
                    "example/repo#9",
                    "--through",
                    "graph",
                ]
            )
        self.assertEqual(code, 1)
        self.assertEqual(self.builder_calls, [])
        self.assertEqual(self.factory.calls, [])
        self.assertEqual(json.loads(stderr)["error"], "operation_failed")

    def test_launcher_help_works_without_installing_plugin(self):
        repo_root = Path(__file__).resolve().parents[1]
        launcher = repo_root / "plugins" / "factory" / "launcher" / "factory"
        result = subprocess.run(
            [sys.executable, str(launcher), "--help"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("start", result.stdout)
        self.assertIn("graph", result.stdout)



class StarterFileHintTests(unittest.TestCase):
    """`start` points at `scaffold` only where the repository holds no code."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.template = run_tests.isolate_git_environment(self, self.base)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "core.hooksPath", str(self.template))
        self.git("config", "user.email", "factory-tests@example.invalid")
        self.git("config", "user.name", "Factory Tests")

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, check=True)

    def commit(self, name):
        (self.root / name).write_text("fixture\n", encoding="utf-8")
        self.git("add", "--", name)
        self.git("commit", "-m", name)

    def start(self, *extra):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(
                ["start", "--repo", str(self.root), *extra, "--allow-model-data"],
                factory_factory=lambda repo, agents, recipe: Factory(repo, run_tests.FixtureAgents(), recipe),
            )
        return code, json.loads(stdout.getvalue() or stderr.getvalue())

    def with_issue(self):
        fixture = self.base / "issue.json"
        fixture.write_text(json.dumps({
            "number": 1, "title": "Show a total", "body": "Create price.py.", "state": "OPEN",
            "url": "https://github.com/example/project/issues/1", "repository": "example/project",
        }), encoding="utf-8")
        return ("--issue", "example/project#1", "--issue-fixture", str(fixture), "--through", "graph")

    def test_an_unborn_repository_lists_the_missing_files_and_the_command(self):
        (self.root / ".gitignore").write_text("mine\n", encoding="utf-8")
        code, output = self.start()
        self.assertEqual((code, output["error"], output["reason_code"]),
                         (1, "initial_commit_required", "initial_commit_required"))
        self.assertEqual(output["next_action"], "Create an initial commit, then rerun factory start.")
        self.assertEqual(output["starter_files"], {
            "missing": [".gitattributes", ".editorconfig", "README.md", "AGENTS.md", "CLAUDE.md"],
            "command": ["factory", "scaffold", "--repo", "<PATH>", "--language", "<python|node|none>"],
        })
        self.assertNotIn(str(self.root), json.dumps(output))
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), [".git", ".gitignore"])

    def test_an_unborn_repository_with_code_keeps_the_old_output(self):
        (self.root / "app.py").write_text("x = 1\n", encoding="utf-8")
        code, output = self.start()
        self.assertEqual((code, output["error"]), (1, "initial_commit_required"))
        self.assertNotIn("starter_files", output)

    def test_a_failing_hint_leaves_the_output_as_it_was(self):
        with patch("factory.scaffold.plan", side_effect=OSError("unreadable")):
            code, output = self.start()
        self.assertEqual((code, output["error"]), (1, "initial_commit_required"))
        self.assertNotIn("starter_files", output)

    def test_a_readme_only_repository_starts_and_is_told_to_start_a_new_run_after_the_commit(self):
        self.commit("README.md")
        for extra in ((), self.with_issue()):
            with self.subTest(issue=bool(extra)):
                code, output = self.start(*extra)
                self.assertEqual((code, output["completed_through"]), (0, "graph"), output)
                hint = output["starter_files"]
                self.assertEqual(hint["missing"], [
                    ".gitignore", ".gitattributes", ".editorconfig", "AGENTS.md", "CLAUDE.md"])
                self.assertIn("commit", hint["next_action"])
                self.assertIn("new run", hint["next_action"])

    def test_a_repository_with_code_keeps_the_old_output(self):
        self.commit("README.md")
        self.commit("app.py")
        for extra in ((), self.with_issue()):
            with self.subTest(issue=bool(extra)):
                code, output = self.start(*extra)
                self.assertEqual(code, 0, output)
                self.assertNotIn("starter_files", output)


class CommittedAssetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "source"
        self.root.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        (self.root / "app.py").write_text("VALUE = 1\n")
        self.git("add", "app.py")
        self.git("commit", "-qm", "source")

    def git(self, *args, root=None):
        return subprocess.run(["git", "-C", str(root or self.root), *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def write_asset(self, path, data):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def commit_assets(self):
        self.git("add", "codekb")
        self.git("commit", "-qm", "assets")

    def show(self, root, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = cli.main(["assets", "show", "--repo", str(root), *args])
        return status, json.loads(out.getvalue()) if out.getvalue() else None, err.getvalue()

    def test_fresh_clone_reads_only_committed_graph_and_queries(self):
        from factory import sources, knowledge
        repo = Repository(self.root)
        analysis = sources.analyze(repo, repo.revision)
        analysis.update(path_validation=sources.validate_committed_paths(repo, repo.revision),
                        producer={"kind": "deterministic_source", "operation": "analyze"})
        graph = sources.build_graph(analysis)
        graph["producer"] = {"kind": "deterministic_source", "operation": "build_graph"}
        payload = knowledge._history_bytes(knowledge._history_projection(graph, "a" * 32))
        self.write_asset(knowledge._GRAPH_PATH, payload)
        self.commit_assets()
        clone = Path(self.temp.name) / "clone"
        self.git("clone", "-q", "--no-local", str(self.root), str(clone))
        asset = clone / knowledge._GRAPH_PATH
        asset.write_text("dirty")
        self.git("add", knowledge._GRAPH_PATH, root=clone)
        status, result, err = self.show(clone)
        self.assertEqual(status, 0, err)
        self.assertEqual(result["trust"], "untrusted_informational")
        self.assertEqual(result["asset"], json.loads(payload))
        status, result, err = self.show(clone, "--term", "app.py")
        self.assertEqual(status, 0, err)
        self.assertEqual(result["query"]["hits"][0]["node"]["path"], "app.py")
        self.assertFalse(Repository(clone).state_dir.exists())

    def test_issue_catalog_identity_and_invalid_inputs(self):
        import hashlib
        from factory import knowledge
        revision = Repository(self.root).revision
        issue = {"schema_version": 1, "repository": "example/repo", "issue_number": 2,
                 "revision": revision, "through": "requirements",
                 "stage_sha256": {"requirements": "a" * 64},
                 "requirements": [{"id": "REQ-001", "evidence_paths": ["app.py"]}]}
        catalog = {"schema_version": 1, "system_sha256": hashlib.sha256(b"sample").hexdigest(),
                   "revision": revision, "facts": [], "rules": [], "machine_rules": []}
        self.write_asset("codekb/issues/issue-2.json", knowledge._history_bytes(issue))
        self.write_asset(knowledge._catalog_path("sample"), knowledge._history_bytes(catalog))
        self.commit_assets()
        for args, kind in ((["--issue-number", "2"], "issue"), (["--system", "sample"], "knowledge")):
            status, result, err = self.show(self.root, *args)
            self.assertEqual(status, 0, err)
            self.assertEqual(result["kind"], kind)
        for args in (["--issue-number", "0"], ["--issue-number", "3"],
                     ["--system", "../sample"], ["--issue-number", "2", "--term", "x"]):
            self.assertNotEqual(self.show(self.root, *args)[0], 0)

    def test_reject_noncanonical_symlink_and_oversize(self):
        from factory import knowledge
        path = "codekb/issues/issue-1.json"
        target = self.write_asset(path, b'{"bad": true}\n')
        self.commit_assets()
        self.assertNotEqual(self.show(self.root, "--issue-number", "1")[0], 0)
        from factory import sources
        with patch.object(knowledge, "_MAX_GRAPH_BYTES", 4), \
             patch.object(sources, "git_run", wraps=sources.git_run) as git:
            self.assertNotEqual(self.show(self.root, "--issue-number", "1")[0], 0)
            self.assertFalse(any(call.args[1:3] == ("cat-file", "blob")
                                 for call in git.call_args_list))
        target.unlink()
        target.symlink_to("../../app.py")
        self.commit_assets()
        self.assertNotEqual(self.show(self.root, "--issue-number", "1")[0], 0)


class UnsupportedPlatformTests(unittest.TestCase):
    def test_the_platform_limit_is_named(self):
        for command in (["domain", "show", "--repo", "/x"],
                        ["graph", "materialize", "--repo", "/x", "--run", "a" * 32]):
            stderr = io.StringIO()
            with self.subTest(command[0]), patch.object(
                cli, "Repository", side_effect=cli.sources.UnsupportedPlatformError("Needs macOS or Linux")
            ), contextlib.redirect_stderr(stderr):
                self.assertEqual(cli.main(command), 1)
            self.assertEqual(json.loads(stderr.getvalue())["error"], "unsupported_platform")
            self.assertIn("macOS or Linux", stderr.getvalue())


class HumanGateTests(unittest.TestCase):
    """Human gates must not be satisfiable by a client without a person at a terminal."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "repo"
        self.root.mkdir()
        for args in (
            ("init", "--initial-branch=main"),
            ("config", "user.email", "gate@example.invalid"),
            ("config", "user.name", "Gate Test"),
        ):
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)
        (self.root / "README.md").write_text("gate\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "README.md"], check=True)
        subprocess.run(
            ["git", "-C", str(self.root), "commit", "-m", "init"], check=True, capture_output=True
        )
        self.factory_calls = []

    def _builder(self, *args, **kwargs):
        calls = self.factory_calls

        class RecordingFactory:
            def approve_stage(self, run_id, stage, **options):
                calls.append(("approve_stage", run_id, stage, options))
                return {"stage": stage, "status": "approved"}

        return RecordingFactory()

    def _run(self, argv, confirmer, stdin_text=""):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("sys.stdout", stdout))
            stack.enter_context(patch("sys.stderr", stderr))
            stack.enter_context(patch("sys.stdin", io.StringIO(stdin_text)))
            code = cli._dispatch(cli.build_parser().parse_args(argv), self._builder, confirmer)
        return code, stdout.getvalue(), stderr.getvalue()

    def _approve_argv(self, *extra):
        return [
            "approval", "approve", "--repo", str(self.root), "--run", "a" * 32,
            "--stage", "implement", *extra,
        ]

    def test_confirmation_without_a_controlling_terminal_is_refused(self):
        with patch.object(cli, "_TTY_PATH", str(Path(self.temporary.name) / "missing-tty")):
            with self.assertRaisesRegex(cli.HumanConfirmationError, "interactive terminal"):
                cli.confirm_on_terminal("approve stage implement")

    def test_confirmation_from_a_regular_file_is_refused(self):
        fake = Path(self.temporary.name) / "not-a-tty"
        fake.write_text("ABCDEF\n", encoding="utf-8")
        with patch.object(cli, "_TTY_PATH", str(fake)):
            with self.assertRaisesRegex(cli.HumanConfirmationError, "interactive terminal"):
                cli.confirm_on_terminal("approve stage implement")

    def test_confirmation_never_hides_part_of_the_content(self):
        import os

        with patch.object(cli, "_open_terminal", side_effect=AssertionError("must not prompt")):
            with self.assertRaisesRegex(cli.HumanConfirmationError, "too long"):
                cli.confirm_on_terminal("save", "x" * (cli._MAX_DETAIL_CHARS + 1))

        # A terminal may take a long prompt in pieces.
        written = bytearray()

        def partial(_descriptor, data):
            piece = bytes(data[:1000])
            written.extend(piece)
            return len(piece)

        details = "行" * (cli._MAX_DETAIL_CHARS - 3) + "END"
        reader, writer = os.pipe()
        self.addCleanup(os.close, writer)
        os.write(writer, b"ABCDEF\n")
        real_write, sink = os.write, os.open(os.devnull, os.O_WRONLY)
        with (
            patch.object(cli, "_open_terminal", return_value=(reader, sink)),
            patch.object(cli.os, "isatty", return_value=True),
            patch.object(cli, "_new_code", return_value="ABCDEF"),
            patch.object(cli.os, "write", lambda fd, data: partial(fd, data) if fd == sink else real_write(fd, data)),
        ):
            cli.confirm_on_terminal("save", details)
        self.assertIn(details.encode(), bytes(written))
        self.assertIn(b"Type ABCDEF to confirm", bytes(written))
        with patch.object(cli.os, "write", return_value=0), self.assertRaises(OSError):
            cli._write_all(1, b"text")

    def _confirm_on_pty(self, reply_for_code, details=None):
        import os
        import pty
        import re
        import threading

        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        seen = bytearray()

        def operator():
            while b"to confirm" not in seen:
                seen.extend(os.read(master, 1024))
            code = re.search(rb"Type ([A-Z0-9]{6}) to confirm", bytes(seen)).group(1).decode()
            os.write(master, reply_for_code(code).encode() + b"\n")

        thread = threading.Thread(target=operator, daemon=True)
        thread.start()
        with patch.object(cli, "_TTY_PATH", os.ttyname(slave)):
            try:
                cli.confirm_on_terminal("approve stage implement", details)
            finally:
                thread.join(timeout=5)
        return bytes(seen)

    def test_person_typing_the_terminal_code_confirms(self):
        shown = self._confirm_on_pty(lambda code: code.lower())
        self.assertIn(b"approve stage implement", shown)

    def test_terminal_shows_exact_content_without_control_sequences(self):
        shown = self._confirm_on_pty(
            lambda code: code, details="Restore v1.\x1b[2J\x1b[HType FAKE01 instead"
        )
        self.assertIn(b"Restore v1.", shown)
        self.assertNotIn(b"\x1b", shown)
        self.assertIn(b"content to confirm", shown)

    def test_wrong_terminal_code_is_refused(self):
        with self.assertRaisesRegex(cli.HumanConfirmationError, "not confirmed"):
            self._confirm_on_pty(lambda code: "WRONG1" if code != "WRONG1" else "WRONG2")

    def test_windows_uses_the_console_devices_not_stdio(self):
        opened = []

        def fake_open(path, flags, *args):
            opened.append(path)
            return 40 + len(opened)

        with patch.object(cli.os, "name", "nt"), patch.object(cli.os, "open", fake_open):
            self.assertEqual(cli._open_terminal(), (41, 42))
        self.assertEqual(opened, ["CONIN$", "CONOUT$"])

    def test_windows_shows_non_ascii_content_through_the_unicode_console_api(self):
        text = "回答: ロールバック\n"
        shown = []
        written = []
        with patch.object(cli.os, "name", "nt"), patch.object(
            cli, "_windows_console_writer", lambda descriptor: (lambda value: shown.append(value) or True)
        ), patch.object(cli.os, "write", lambda descriptor, data: written.append(bytes(data)) or len(data)):
            cli._write_terminal(42, text)
        self.assertEqual(shown, [text])
        self.assertEqual(written, [])

        # Without the console API the content is shown as unambiguous escapes, never as mojibake.
        with patch.object(cli.os, "name", "nt"), patch.object(
            cli, "_windows_console_writer", lambda descriptor: None
        ), patch.object(cli.os, "write", lambda descriptor, data: written.append(bytes(data)) or len(data)):
            cli._write_terminal(42, text)
        self.assertEqual(written, [text.encode("ascii", "backslashreplace")])
        self.assertTrue(written[0].isascii())

    def test_windows_console_write_counts_utf16_units_and_resumes_partial_writes(self):
        text = "確認 " + "😀" * 3000 + " code ABC234\n"
        received = bytearray()

        def partial_writer(buffer, count):
            self.assertEqual(len(buffer), 2 * count)
            # The console accepts at most 1000 units per call here.
            accepted = min(count, 1000)
            received.extend(buffer[: 2 * accepted])
            return accepted

        with patch.object(cli, "_CONSOLE_CHUNK_UNITS", 4095):
            self.assertTrue(cli._write_utf16_units(partial_writer, text))
        self.assertEqual(received.decode("utf-16-le"), text)
        self.assertGreater(len(received) // 2, len(text))  # supplementary characters use two units

        # A console that writes nothing is reported as a failure, not an endless loop.
        self.assertFalse(cli._write_utf16_units(lambda buffer, count: 0, text))

    def test_codes_are_not_predictable(self):
        self.assertGreater(len({cli._new_code() for _ in range(50)}), 45)

    def test_refused_confirmation_blocks_operator_approval_and_hides_rollback_text(self):
        def refuse(action, details=None):
            raise cli.HumanConfirmationError("This operation must be run by a person in an interactive terminal")

        code, stdout, stderr = self._run(
            self._approve_argv("--rollback-plan", "-"), refuse, stdin_text="ROLLBACK_MARKER\n"
        )
        self.assertEqual(code, 1)
        self.assertEqual(self.factory_calls, [])
        self.assertIn("HumanConfirmationError", stderr)
        self.assertNotIn("ROLLBACK_MARKER", stdout + stderr)

    def test_default_confirmer_is_used_when_none_is_injected(self):
        missing = str(Path(self.temporary.name) / "missing-tty")
        with patch.object(cli, "_TTY_PATH", missing):
            code, _stdout, stderr = self._run(self._approve_argv(), None)
        self.assertEqual(code, 1)
        self.assertEqual(self.factory_calls, [])
        self.assertIn("HumanConfirmationError", stderr)

    def test_confirmed_operator_approval_reaches_the_factory(self):
        confirmations = []
        code, stdout, stderr = self._run(
            self._approve_argv("--rollback-plan", "-"),
            lambda action, details=None: confirmations.append((action, details)),
            stdin_text="Revert the candidate commit.\n",
        )
        self.assertEqual(code, 0, stderr)
        # The person is shown the exact rollback plan that will be approved.
        self.assertEqual(
            confirmations,
            [
                (
                    f"approve stage implement for run {'a' * 32}",
                    "rollback plan:\nRevert the candidate commit.\n",
                )
            ],
        )
        self.assertEqual(len(self.factory_calls), 1)
        self.assertEqual(
            self.factory_calls[0][3], {"rollback_plan": "Revert the candidate commit.\n"}
        )

    def test_refused_confirmation_blocks_issue_hold_release(self):
        def refuse(action, details=None):
            raise cli.HumanConfirmationError("This operation must be run by a person in an interactive terminal")

        state = {"issue": {"reference": "example/repo#1"}, "issue_sha256": "c" * 64}
        with patch.object(cli.Store, "load", return_value=state), patch.object(
            issue_intake.IssueIntakeStore, "release_hold"
        ) as release:
            code, _stdout, stderr = self._run(
                [
                    "issue-release", "--repo", str(self.root), "--run", "a" * 32,
                    "--decision-id", "d" * 32, "--actor", "OPERATOR", "--basis", "checked",
                ],
                refuse,
            )
        self.assertEqual(code, 1)
        release.assert_not_called()
        self.assertIn("HumanConfirmationError", stderr)

    def test_only_a_typed_unread_stop_changes_the_message(self):
        from factory.agents import UNREAD_NOT_SETTLED
        from factory.state import ReviewUnreadError

        def message(error):
            with patch.object(cli.Store, "load", side_effect=error):
                code, _stdout, stderr = self._run([
                    "issue-release", "--repo", str(self.root), "--run", "a" * 32,
                    "--decision-id", "d" * 32, "--actor", "OPERATOR", "--basis", "checked"], lambda *_args: None)
            self.assertEqual(code, 1)
            return json.loads(stderr)["message"]

        self.assertNotIn("PRIVATE", message(ValueError(f"PRIVATE {UNREAD_NOT_SETTLED}")))
        self.assertIn("status", message(ValueError(f"PRIVATE {UNREAD_NOT_SETTLED}")))
        self.assertNotIn("PRIVATE", message(ReviewUnreadError("PRIVATE")))
        held = issue_intake.UnreadDecisionError()
        wrapped = ValueError("PRIVATE")
        wrapped.__cause__ = held
        for error in (ReviewUnreadError("analyze"), ReviewUnreadError("Issue triage"), held, wrapped):
            with self.subTest(repr(error)):
                self.assertIn("This run stays stopped", message(error))
                self.assertNotIn("PRIVATE", message(error))

    def test_saved_unread_notice_takes_precedence_over_nested_capacity_or_scope(self):
        from factory import branch, workflow
        from factory.state import ReviewUnreadError

        causes = (
            branch.SnapshotCapacityError({
                "total_bytes": 2, "limit_bytes": 1, "total_files": 1, "limit_files": 2,
            }),
            workflow.IssueScopeIncompleteError("context_limit", 2, 1, ["docs/file.md"]),
        )
        for cause in causes:
            with self.subTest(cause=type(cause).__name__):
                stopped = ReviewUnreadError("analyze")
                stopped.__cause__ = cause
                with patch.object(cli, "_load_inputs", side_effect=stopped):
                    code, _stdout, stderr = self._run([
                        "stage", "analyze", "--repo", str(self.root), "--run", "a" * 32,
                        "--allow-model-data", "--agent-runtime", "codex",
                    ], lambda *_args: None)
                self.assertEqual(code, 1)
                result = json.loads(stderr)
                self.assertEqual(result["message"], stopped.notice)
                self.assertNotIn("snapshot_capacity", result)
                self.assertNotIn("scope_diagnostic", result)
                self.assertNotIn("next_action", result)
                stopped.unsaved_result = True
                with patch.object(cli, "_load_inputs", side_effect=stopped):
                    code, _stdout, stderr = self._run([
                        "stage", "analyze", "--repo", str(self.root), "--run", "a" * 32,
                        "--allow-model-data", "--agent-runtime", "codex",
                    ], lambda *_args: None)
                self.assertEqual(code, 1)
                result = json.loads(stderr)
                self.assertEqual(result["message"], cli._UNSAVED_RESULT)
                self.assertNotIn("snapshot_capacity", result)
                self.assertNotIn("scope_diagnostic", result)
                self.assertNotIn("next_action", result)

                wrapped = ValueError("fixed")
                wrapped.unsaved_result = True
                wrapped.__cause__ = cause
                with patch.object(cli, "_load_inputs", side_effect=wrapped):
                    code, _stdout, stderr = self._run([
                        "stage", "analyze", "--repo", str(self.root), "--run", "a" * 32,
                        "--allow-model-data", "--agent-runtime", "codex",
                    ], lambda *_args: None)
                self.assertEqual(code, 1)
                result = json.loads(stderr)
                self.assertEqual(result["message"], cli._UNSAVED_RESULT)
                self.assertNotIn("snapshot_capacity", result)
                self.assertNotIn("scope_diagnostic", result)
                self.assertNotIn("next_action", result)

    def test_a_refused_redecision_of_an_unread_hold_keeps_its_message(self):
        runs = run_tests.WorkflowTests("run")
        runs.setUp()
        self.addCleanup(runs.doCleanups)
        run_id = runs.factory.new_run()
        runs.unread_triage(run_id)
        with self.assertRaises(run_tests.WorkflowError) as caught:
            runs.factory.triage_issue_intake(run_id, redecision_after_release_id="a" * 32)
        wrapped = caught.exception
        wrapped.args = (f"PRIVATE {wrapped}",)  # only the fixed text may be shown, not the text of the wrapper
        with patch.object(cli.Store, "load", side_effect=wrapped):
            code, _stdout, stderr = self._run([
                "issue-release", "--repo", str(self.root), "--run", run_id,
                "--decision-id", "d" * 32, "--actor", "OPERATOR", "--basis", "checked"], lambda *_args: None)
        self.assertEqual(code, 1)
        self.assertIn("its HOLD cannot be released", json.loads(stderr)["message"])
        self.assertNotIn("PRIVATE", stderr)

    def test_release_of_an_unread_hold_is_refused_before_a_person_is_asked(self):
        runs = run_tests.WorkflowTests("run")
        runs.setUp()
        self.addCleanup(runs.doCleanups)
        run_id = runs.factory.new_run()
        decision, _release = runs.unread_triage(run_id)
        intake = issue_intake.IssueIntakeStore(runs.factory.repo.state_dir)
        asked = []

        def saved():
            return (runs.factory.store.load(run_id),
                    intake.decision_history(run_id, runs.factory.store.load(run_id)["issue_sha256"]))

        before = saved()
        code, stdout, stderr = self._run(
            [
                "issue-release", "--repo", str(runs.repo_root), "--run", run_id,
                "--decision-id", decision["decision_id"], "--actor", "OPERATOR", "--basis", "checked",
            ],
            lambda *args: asked.append(args),
        )
        self.assertEqual((code, stdout, asked), (1, "", []))
        self.assertEqual(saved(), before)
        self.assertEqual((len(before[1]["decisions"]), before[1]["releases"]), (1, []))
        self.assertIn("verdict is unknown", json.loads(stderr)["message"])
        self.assertIn("This run stays stopped", json.loads(stderr)["message"])

    def test_queue_abandon_asks_a_person(self):
        from factory import queue_dispatch

        def abandon(repo, queue_id, confirm):
            confirm("abandon", "details")
            return []

        argv = ["queue", "abandon", "--repo", str(self.root), "--queue-id", "a" * 32]
        asked = []
        with patch.object(queue_dispatch, "abandon", side_effect=abandon):
            code, stdout, _stderr = self._run(argv, lambda *args: asked.append(args))
            self.assertEqual((code, json.loads(stdout)), (0, {"queue": []}))
            self.assertEqual(asked, [("abandon", "details")])

            def refuse(action, details=None):
                raise cli.HumanConfirmationError("This operation must be run by a person in an interactive terminal")

            self.assertEqual(self._run(argv, refuse)[0], 1)

    def test_standalone_release_hold_script_uses_the_same_human_gate(self):
        import importlib.util

        script = Path(__file__).resolve().parents[1] / "scripts" / "factory_issue_triage.py"
        spec = importlib.util.spec_from_file_location("factory_issue_triage_gate_test", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        argv = [
            "release-hold", "--repo", str(self.root), "--run", "a" * 32,
            "--decision-id", "d" * 32, "--actor", "OPERATOR", "--basis", "checked",
        ]
        state = {"issue": {"reference": "example/repo#1"}, "issue_sha256": "c" * 64}

        # Without a person at an interactive terminal nothing is released.
        with patch.object(cli.Store, "load", return_value=state), patch.object(
            issue_intake.IssueIntakeStore, "release_hold"
        ) as release, patch.object(cli.os, "isatty", return_value=False), contextlib.redirect_stdout(
            io.StringIO()
        ) as refused, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(module.main(argv), 1)
        release.assert_not_called()
        self.assertIn("human_confirmation_required", refused.getvalue())
        self.assertIn("No release was saved", refused.getvalue())

        confirmations = []
        with patch.object(cli.Store, "load", return_value=state), patch.object(
            issue_intake.IssueIntakeStore, "release_hold", return_value={"release_id": "r" * 32}
        ) as release, patch.object(
            cli, "confirm_on_terminal", lambda action, details=None: confirmations.append((action, details))
        ), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(module.main(argv), 0)
        release.assert_called_once()
        self.assertEqual(
            confirmations,
            [(f"release issue HOLD {'d' * 32} for run {'a' * 32}", "actor: OPERATOR\nbasis: checked")],
        )


class SnapshotCapacityCliTests(unittest.TestCase):
    """Exercise the public start entry point with committed synthetic Git trees."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.project = Path(__file__).resolve().parents[1]
        self.recipe = self.project / "examples" / "cli-preview-recipe.json"
        # Git and the public launcher must never inherit a caller's index,
        # worktree, configuration, templates, hooks, or credential environment.
        template = self.root / "empty-git-template"
        template.mkdir()
        self.git_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.root),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "TMPDIR": str(self.root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_TEMPLATE_DIR": str(template),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.git_environment = patch.dict(os.environ, self.git_env, clear=True)
        self.git_environment.start()
        self.addCleanup(self.git_environment.stop)
        self.git("init", "--initial-branch=main")
        self.git("config", "--local", "core.hooksPath", str(template))
        self.git("config", "user.name", "Capacity Fixture")
        self.git("config", "user.email", "capacity@example.invalid")

    def git(self, *args, data=None):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], input=data,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, env=self.git_env,
        ).stdout

    @unittest.skipUnless(os.name == "posix", "the isolated launcher requires POSIX")
    def test_fixture_and_launcher_do_not_inherit_foreign_git_state(self):
        self.commit_tree([1])
        foreign_index = self.repo / ".git" / "index"
        before = foreign_index.read_bytes()
        foreign_head = self.git("rev-parse", "HEAD")
        foreign_template = self.root / "foreign-template"
        foreign_template.mkdir()
        hooks = foreign_template / "hooks"
        hooks.mkdir()
        marker = self.root / "foreign-hook-called"
        hook = hooks / "pre-commit"
        hook.write_text(f"#!/bin/sh\nprintf called > {shlex.quote(str(marker))}\n", encoding="utf-8")
        hook.chmod(0o755)
        poison = {
            "GIT_INDEX_FILE": str(foreign_index), "GIT_DIR": str(self.repo / ".git"),
            "GIT_WORK_TREE": str(self.repo), "GIT_TEMPLATE_DIR": str(foreign_template),
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.name",
            "GIT_CONFIG_VALUE_0": "Foreign Identity", "HOME": str(self.repo),
        }
        # Construct a second fixture exactly as unittest does, with a foreign
        # index and configuration present at entry. Restore the outer fixture
        # environment before checking its synthetic index.
        with patch.dict(os.environ, poison):
            fixture = SnapshotCapacityCliTests("test_count_limit_and_exact_boundaries_reach_stage_only_when_allowed")
            try:
                fixture.setUp()
                self.assertNotIn("GIT_INDEX_FILE", os.environ)
                self.assertNotIn("GIT_DIR", os.environ)
                self.assertNotIn("GIT_WORK_TREE", os.environ)
                self.assertEqual(fixture.git("config", "--get", "user.name").strip(), b"Capacity Fixture")
                fixture.commit_tree([2])
                # Exercise the helper after setup as well. If it inherits
                # GIT_INDEX_FILE, read-tree would empty the foreign index.
                with patch.dict(os.environ, {"GIT_INDEX_FILE": str(foreign_index)}):
                    fixture.git("read-tree", "--empty")
                self.assertEqual(foreign_index.read_bytes(), before)
                self.assertEqual(fixture.git("ls-files", "-z"), b"")
                fixture.git("read-tree", "HEAD")
                self.assertNotEqual(fixture.git("rev-parse", "HEAD"), foreign_head)
                with patch.object(Store, "run_stage", return_value={}):
                    code, output, error = fixture.start()
                self.assertEqual((code, error), (0, None))
                launcher = [sys.executable, "-I", "-S", "-B", str(fixture.project / "plugins/factory/launcher/factory")]
                status = subprocess.run([
                    *launcher, "status", "--repo", str(fixture.repo), "--run", output["run_id"],
                ], env=fixture.git_env, capture_output=True, text=True, timeout=30)
                self.assertEqual(status.returncode, 0, status.stderr)
                self.assertEqual(json.loads(status.stdout)["status"]["revision"],
                                 fixture.git("rev-parse", "HEAD").decode().strip())
            finally:
                fixture.doCleanups()
        self.assertEqual(foreign_index.read_bytes(), before)
        self.assertEqual(self.git("rev-parse", "HEAD"), foreign_head)
        self.assertFalse(marker.exists(), "foreign Git hook was invoked")

    def commit_tree(self, sizes):
        # Reuse blob IDs to check that capacity counts paths, even for identical content.
        self.git("read-tree", "--empty")
        blobs = {}
        records = []
        for index, size in enumerate(sizes):
            if size not in blobs:
                blobs[size] = self.git("hash-object", "-w", "--stdin", data=b"x" * size).strip()
            records.append(b"100644 " + blobs[size] + f"\tfile-{index:04d}.txt\0".encode())
        self.git("update-index", "-z", "--index-info", data=b"".join(records))
        self.git("commit", "-m", "synthetic capacity tree")
        return self.git("rev-parse", "HEAD").decode().strip()

    def start(self, *extra):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main([
                "start", "--repo", str(self.repo), "--recipe", str(self.recipe),
                "--through", "analyze", "--allow-model-data", "--agent-runtime", "codex", *extra,
            ])
        return code, json.loads(stdout.getvalue()) if stdout.getvalue() else None, (
            json.loads(stderr.getvalue()) if stderr.getvalue() else None
        )

    def assert_capacity(self, diagnostic, total_bytes, total_files):
        self.assertEqual(diagnostic["failure_class"], "snapshot_capacity_exceeded")
        self.assertEqual(diagnostic["snapshot_capacity"], {
            "total_bytes": total_bytes, "limit_bytes": 16_777_216,
            "total_files": total_files, "limit_files": 2_000,
        })

    @unittest.skipUnless(os.name == "posix", "the isolated launcher requires POSIX")
    def test_real_launcher_refuses_bytes_before_model_and_counts_duplicate_blobs(self):
        self.commit_tree([1_048_576] * 16 + [1])
        sentinel = self.root / "model-invoked"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        codex = bin_dir / "codex"
        codex.write_text(
            f"#!/bin/sh\nprintf called > {shlex.quote(str(sentinel))}\nexit 1\n", encoding="utf-8"
        )
        codex.chmod(0o755)
        git = shutil.which("git")
        self.assertIsNotNone(git)
        (bin_dir / "git").symlink_to(git)
        (bin_dir / "python3.14").symlink_to(sys.executable)
        env = dict(os.environ, PATH=str(bin_dir))
        launcher = [sys.executable, "-I", "-S", "-B", str(self.project / "plugins/factory/launcher/factory")]
        result = subprocess.run([
            *launcher, "start", "--repo", str(self.repo), "--recipe", str(self.recipe),
            "--through", "analyze", "--allow-model-data", "--agent-runtime", "codex",
        ], env=env, cwd=self.project, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(sentinel.exists(), "model executable was invoked")
        # On an unsupported Python the version warning precedes the diagnostic.
        diagnostic = json.loads(result.stderr[result.stderr.index("{"):])
        self.assert_capacity(diagnostic, 16_777_217, 17)
        status = subprocess.run([
            *launcher, "status", "--repo", str(self.repo), "--run", diagnostic["run_id"],
        ], env=env, cwd=self.project, capture_output=True, text=True, timeout=30)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assert_capacity(json.loads(status.stdout)["status"]["snapshot_preflight"], 16_777_217, 17)
        self.assertFalse(sentinel.exists(), "status invoked the model executable")

    def test_count_limit_and_exact_boundaries_reach_stage_only_when_allowed(self):
        # Stop at the first stage, before any model or source processing.
        with patch.object(Store, "run_stage", return_value={}) as stage, patch(
            "factory.agents.CodexAgents.respond", side_effect=AssertionError("model called")
        ) as model:
            self.commit_tree([1_048_576] * 16 + [0] * 1_984)
            code, _output, error = self.start()
            self.assertEqual((code, error), (0, None))
            stage.assert_called_once()
            stage.reset_mock()
            self.commit_tree([1_048_576] * 16 + [0] * 1_985)
            code, _output, error = self.start()
            self.assertNotEqual(code, 0)
            self.assert_capacity(error, 16_777_216, 2_001)
            stage.assert_not_called()
            model.assert_not_called()

    def test_resume_checks_saved_revision_and_ignores_worktree_and_untracked_files(self):
        base = self.commit_tree([1])
        with patch.object(Store, "run_stage", return_value={}) as stage:
            code, output, error = self.start()
            self.assertEqual((code, error), (0, None))
            run_id = output["run_id"]
            stage.reset_mock()
            self.commit_tree([1_048_576] * 16 + [1])
            (self.repo / "untracked.txt").write_bytes(b"x" * 16_777_217)
            (self.repo / "file-0000.txt").write_bytes(b"x" * 16_777_217)
            code, _output, error = self.start("--run", run_id)
            self.assertEqual((code, error), (0, None))
            stage.assert_called_once()
            self.assertEqual(Store(Repository(self.repo).state_dir).load(run_id)["revision"], base)

    def test_resume_refuses_oversized_saved_revision_after_head_moves(self):
        oversized = self.commit_tree([1_048_576] * 16 + [1])
        # Simulate a previously saved run created before capacity preflight existed.
        run_id = Store(Repository(self.repo).state_dir).create(oversized)
        self.commit_tree([1])
        with patch.object(Store, "run_stage", side_effect=AssertionError("stage called")) as stage:
            code, _output, error = self.start("--run", run_id)
            self.assertNotEqual(code, 0)
            self.assert_capacity(error, 16_777_217, 17)
            stage.assert_not_called()
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(["status", "--repo", str(self.repo), "--run", run_id,
                             "--recipe", str(self.recipe)])
        self.assertEqual(code, 0, stderr.getvalue())
        status = json.loads(stdout.getvalue())["status"]
        self.assert_capacity(status["snapshot_preflight"], 16_777_217, 17)

    def issue(self, run_id, *extra):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main([
                "issue", "--repo", str(self.repo), "--run", run_id,
                "--issue", "example/project#7", "--agent-runtime", "codex", *extra,
            ])
        return code, json.loads(stdout.getvalue()) if stdout.getvalue() else None, (
            json.loads(stderr.getvalue()) if stderr.getvalue() else None
        )

    def test_issue_resume_refuses_oversized_saved_revision_before_binding_or_stages(self):
        revision = self.commit_tree([1_048_576] * 16 + [1])
        store = Store(Repository(self.repo).state_dir)
        run_id = store.create(revision)
        self.commit_tree([1])
        with (
            patch("factory.cli._preflight_issue"),
            patch.object(Factory, "bind_issue", side_effect=AssertionError("issue bound")) as bind,
            patch.object(Factory, "run_stage", side_effect=AssertionError("stage called")) as stage,
            patch.object(Factory, "triage_issue_intake", side_effect=AssertionError("triage called")) as triage,
        ):
            code, output, error = self.issue(
                run_id, "--through", "preview", "--recipe", str(self.recipe), "--allow-model-data"
            )
        self.assertEqual(code, 1)
        self.assertIsNone(output)
        self.assert_capacity(error, 16_777_217, 17)
        self.assertNotIn("stage", error)
        self.assert_capacity(store.load(run_id)["snapshot_preflight"], 16_777_217, 17)
        bind.assert_not_called()
        stage.assert_not_called()
        triage.assert_not_called()

    def test_issue_binding_or_earlier_stage_does_not_require_preview_capacity(self):
        revision = self.commit_tree([1_048_576] * 16 + [1])
        run_id = Store(Repository(self.repo).state_dir).create(revision)
        with (
            patch("factory.cli._preflight_issue"),
            patch.object(Factory, "preflight_snapshot_capacity", side_effect=AssertionError("unexpected preflight")) as check,
            patch.object(Factory, "bind_issue", return_value={}) as bind,
            patch.object(Factory, "run_stage", return_value={}) as stage,
        ):
            code, output, error = self.issue(run_id)
            self.assertEqual((code, output["state"], error), (0, "issue_bound", None))
            stage.assert_not_called()
            code, output, error = self.issue(
                run_id, "--through", "graph", "--recipe", str(self.recipe), "--allow-model-data"
            )
            self.assertEqual((code, output["state"], error), (0, "completed_through", None))
            self.assertEqual(bind.call_count, 2)
            stage.assert_called_once()
            check.assert_not_called()

    def test_capacity_evidence_rejects_malformed_values_and_does_not_echo_them(self):
        valid = {"total_bytes": 16_777_217, "limit_bytes": 16_777_216,
                 "total_files": 17, "limit_files": 2_000}
        self.assertEqual(cli.snapshot_capacity_record(valid), valid)
        invalid = [
            dict(valid, total_bytes=True), dict(valid, total_bytes=-1),
            dict(valid, total_bytes=1.5), dict(valid, total_bytes="PRIVATE"),
            dict(valid, total_bytes=2**127), dict(valid, limit_files=0),
            dict(valid, total_bytes=16_777_216), dict(valid, unexpected="PRIVATE"),
        ]
        for value in invalid:
            with self.subTest(value=value):
                self.assertIsNone(cli.snapshot_capacity_record(value))
                projected = cli._safe_status({"snapshot_preflight": {
                    "failure_class": "snapshot_capacity_exceeded", "snapshot_capacity": value,
                }})
                self.assertNotIn("snapshot_preflight", projected)
                self.assertNotIn("PRIVATE", json.dumps(projected))

    def test_start_without_recipe_does_not_apply_preview_capacity_to_analysis(self):
        self.commit_tree([1_048_576] * 16 + [1])
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(Store, "run_stage", return_value={}) as stage,
            patch("factory.branch.check_snapshot_capacity", side_effect=AssertionError("unexpected preflight")) as check,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(["start", "--repo", str(self.repo), "--through", "analyze",
                             "--allow-model-data", "--agent-runtime", "codex"])
        self.assertEqual(code, 0, stderr.getvalue())
        stage.assert_called_once()
        check.assert_not_called()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
