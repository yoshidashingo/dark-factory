"""Optional Docker-backed end-to-end coverage for a deterministic local run."""

from __future__ import annotations

import contextlib
import io
import json
import multiprocessing
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import agents as agent_adapter, cli, delivery, issue_intake, workflow
from factory.agents import CodexAgents
from factory.preview import _IMAGE_ID_RE
from factory.sources import Repository
from factory.state import STAGES, Store
from factory.workflow import Factory


class E2EFixtureAgents:
    """Return bounded synthetic worker output and independent pass reviews."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self._sequence = 0

    def respond(self, stage, role, instructions, data, schema):
        self._sequence += 1
        session_id = f"fixture-e2e-{self._sequence:04d}"
        self.calls.append((stage, role, session_id))
        metadata = {
            "session_id": session_id,
            "requested_model": "synthetic-fixture",
            "requested_effort": "deterministic",
        }
        if stage == "issue_triage":
            if role == "worker":
                return (
                    {
                        "decision": "adopt",
                        "rationale": "The fixture issue has an actionable bounded scope.",
                        "reasons": ["The requested change is testable."],
                        "dependencies": [],
                        "estimate_minutes": 30,
                        "reconsideration": "Revisit if the approved scope changes.",
                    },
                    metadata,
                )
            return (
                {
                    "verdict": "PASS",
                    "decision": "adopt",
                    "rationale": "The independent issue decision matches the worker.",
                },
                metadata,
            )
        if role == "reviewer":
            response = {
                "verdict": "PASS",
                "evidence": ["Reviewed the pinned artifact and deterministic gates."],
                "reason_code": "none",
                "feedback_ids": [],
            }
            if "repair_findings" in schema.get("properties", {}):
                response["repair_findings"] = []
            return response, metadata
        if stage == "requirements":
            return (
                {
                    "summary": "Add a visible review status to the checkout page.",
                    "requirements": [
                        {
                            "id": "REQ-001",
                            "text": "Show the review completion message on the checkout page.",
                            "source": "issue",
                            "evidence_paths": ["index.html"],
                        }
                    ],
                    "open_questions": [],
                    "assumptions": [],
                    "clarification_resolutions": [],
                    "unverified_statements": [],
                },
                metadata,
            )
        if stage == "spec":
            return (
                {
                    "summary": "The checkout page displays the requested review message.",
                    "criteria": [
                        {
                            "id": "AC-001",
                            "requirement_id": "REQ-001",
                            "given": "The checkout page is loaded.",
                            "when": "The review status is rendered.",
                            "then": "The review completion message is visible.",
                            "check_ids": ["visible-message"],
                        }
                    ],
                    "lean": {
                        "decision": "not_applicable",
                        "property": "The change adds one static paragraph.",
                        "rationale": "No stateful behavior or ordering invariant is introduced.",
                        "scope": "The visible content in index.html.",
                    },
                },
                metadata,
            )
        if stage == "implement":
            return (
                {
                    "summary": "Add the requested visible review status message.",
                    "edits": [
                        {
                            "path": "index.html",
                            "content": (
                                "<!doctype html>\n"
                                "<html><head><title>Checkout</title></head>\n"
                                "<body><h1>Checkout</h1>"
                                '<p id="review-status">Factory review complete.</p></body></html>\n'
                            ),
                        }
                    ],
                },
                metadata,
            )
        raise AssertionError(f"Unexpected worker stage: {stage}")


def _recipe() -> dict[str, object]:
    return {
        "version": 1,
        "image": "python:3.12-slim",
        "argv": [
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
        "checks": [
            {
                "id": "html-structure",
                "category": "static",
                "description": "Check that the exported page is a complete HTML document.",
                "argv": [
                    "python3",
                    "-I",
                    "-c",
                    "from pathlib import Path; page=Path('/workspace/index.html').read_text(); lower=page.casefold(); assert lower.startswith('<!doctype html>') and '</html>' in lower",
                ],
            },
            {
                "id": "visible-message",
                "category": "acceptance",
                "description": "Check that the requested review message is visible in the page.",
                "regression_paths": ["index.html"],
                "argv": [
                    "python3",
                    "-I",
                    "-c",
                    "from pathlib import Path; assert 'Factory review complete.' in Path('/workspace/index.html').read_text()",
                ],
            },
            {
                "id": "no-active-content",
                "category": "red_team",
                "description": "Reject inline scripts and externally loaded page resources.",
                "argv": [
                    "python3",
                    "-I",
                    "-c",
                    "from pathlib import Path; page=Path('/workspace/index.html').read_text().casefold(); assert '<script' not in page and 'http:' not in page and 'https:' not in page",
                ],
            },
        ],
    }


@unittest.skipUnless(
    os.environ.get("FACTORY_TEST_DOCKER") == "1",
    "set FACTORY_TEST_DOCKER=1 to run the local Docker end-to-end check",
)
class DockerFactoryEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        snapshot_root_patch = patch(
            "factory.workflow._default_snapshot_root",
            return_value=self.root / "snapshots",
        )
        snapshot_root_patch.start()
        self.addCleanup(snapshot_root_patch.stop)
        self.repo_root = self.root / "synthetic-repo"
        self.repo_root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("remote", "add", "origin", "https://github.com/example/project.git")
        self.git("config", "user.email", "factory-e2e@example.invalid")
        self.git("config", "user.name", "Factory E2E Fixture")
        (self.repo_root / "index.html").write_text(
            "<!doctype html>\n<html><head><title>Checkout</title></head>\n"
            "<body><h1>Checkout</h1></body></html>\n",
            encoding="utf-8",
        )
        (self.repo_root / "README.md").write_text(
            "# Synthetic checkout\n\nSee the [acceptance policy](docs/acceptance.md).\n",
            encoding="utf-8",
        )
        (self.repo_root / "docs").mkdir()
        (self.repo_root / "docs" / "acceptance.md").write_text(
            "# Acceptance policy\n\nThe checkout status message is visible to the user.\n",
            encoding="utf-8",
        )
        self.git("add", "index.html", "README.md", "docs/acceptance.md")
        self.git("commit", "-m", "create synthetic checkout fixture")
        self.base_revision = self.git_text("rev-parse", "HEAD")
        self.initial_branch = self.git_text("symbolic-ref", "--short", "HEAD")
        self.initial_index = self.git("ls-files", "--stage").stdout
        self.initial_page = (self.repo_root / "index.html").read_bytes()

        self.issue_fixture = self.root / "issue.json"
        self.issue_fixture.write_text(
            json.dumps(
                {
                    "number": 17,
                    "title": "Add checkout review status",
                    "body": "Add a visible 'Factory review complete.' message to the checkout page.",
                    "state": "OPEN",
                    "url": "https://github.com/example/project/issues/17",
                    "repository": "example/project",
                }
            ),
            encoding="utf-8",
        )
        self.recipe_path = self.root / "preview-recipe.json"
        self.recipe_path.write_text(json.dumps(_recipe()), encoding="utf-8")
        self.assertFalse(self.recipe_path.is_relative_to(self.repo_root))
        self.assertFalse(self.issue_fixture.is_relative_to(self.repo_root))
        self.holdout_path = self.root / "operator-holdout.json"
        self.holdout_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "files": [
                        {
                            "path": "checks/checkout.py",
                            "content": (
                                "from pathlib import Path\n"
                                "page = Path('/workspace/index.html').read_text()\n"
                                "assert 'Factory review complete.' in page\n"
                            ),
                        }
                    ],
                    "checks": [
                        {
                            "id": "external-checkout",
                            "category": "acceptance",
                            "description": "Check the operator-supplied checkout scenario.",
                            "file": "checks/checkout.py",
                            "argv": [
                                "python3",
                                "-I",
                                "/factory-holdout/checks/checkout.py",
                            ],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.holdout = delivery.load_holdout_scenario(self.holdout_path, self.repo_root)
        self.auth_dir = self.root / "runtime-auth"

        self.agents = E2EFixtureAgents()
        self.factories: list[Factory] = []

        def factory_builder(repo, _cli_agents, recipe, *, holdout_scenario=None):
            factory = Factory(
                repo,
                self.agents,
                recipe=recipe,
                holdout_scenario=holdout_scenario,
            )
            self.factories.append(factory)
            return factory

        self.factory_builder = factory_builder

    def git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(self.repo_root), *args],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def git_text(self, *args: str) -> str:
        return self.git(*args).stdout.strip()

    @staticmethod
    def run_cli(args: list[str], factory_builder) -> tuple[int, dict[str, object], str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(args, factory_factory=factory_builder)
        output = stdout.getvalue()
        if not output:
            raise AssertionError(f"CLI produced no JSON output: {stderr.getvalue()}")
        return code, json.loads(output), stderr.getvalue()

    def test_cli_start_runs_reviewed_docker_workflow_through_report(self) -> None:
        scratch = self.root / "scratch"
        scratch.mkdir()
        real_deployment = workflow.preview.deployment
        deployments = []

        def track_deployment(snapshot, recipe, **kwargs):
            deployment = real_deployment(snapshot, recipe, **kwargs)
            deployments.append(deployment)
            return deployment

        with (
            patch("factory.workflow.tempfile.gettempdir", return_value=str(scratch)),
            patch("factory.workflow.preview.deployment", side_effect=track_deployment),
            patch.dict(os.environ, {"FACTORY_AUTH_DIR": str(self.auth_dir)}),
        ):
            code, result, stderr = self.run_cli(
                [
                    "start",
                    "--repo",
                    str(self.repo_root),
                    "--issue",
                    "example/project#17",
                    "--issue-fixture",
                    str(self.issue_fixture),
                    "--recipe",
                    str(self.recipe_path),
                    "--holdout-scenario",
                    str(self.holdout_path),
                    "--allow-model-data",
                ],
                self.factory_builder,
            )

        self.assertEqual(code, 0, stderr)
        self.assertEqual(stderr, "")
        self.assertEqual(result["state"], "completed_through")
        self.assertEqual(result["completed_through"], "report")
        run_id = result["run_id"]
        self.assertRegex(run_id, r"^[0-9a-f]{32}$")

        self.assertEqual(self.git_text("rev-parse", "HEAD"), self.base_revision)
        self.assertEqual(self.git_text("symbolic-ref", "--short", "HEAD"), self.initial_branch)
        graph_path = "codekb/graphs/graph.json"
        self.assertEqual(
            self.git("ls-files", "--stage", "--", ".", f":(exclude){graph_path}").stdout,
            self.initial_index,
        )
        self.assertEqual(self.git("diff", "--cached", "--name-only").stdout.strip(), graph_path)
        self.assertEqual(
            self.git("status", "--porcelain", "--untracked-files=all").stdout,
            f"A  {graph_path}\n",
        )
        self.assertTrue((self.repo_root / graph_path).is_file())
        self.assertEqual((self.repo_root / "index.html").read_bytes(), self.initial_page)

        with patch.dict(os.environ, {"FACTORY_AUTH_DIR": str(self.auth_dir)}):
            status_code, status_result, status_stderr = self.run_cli(
                ["status", "--repo", str(self.repo_root), "--run", run_id],
                self.factory_builder,
            )
        self.assertEqual(status_code, 0, status_stderr)
        self.assertEqual(status_stderr, "")
        status = status_result["status"]
        self.assertIsNone(status["stop_gate"])
        self.assertEqual(status["issue"]["number"], 17)
        self.assertEqual(status["issue"]["repository"], "example/project")
        self.assertEqual(status["revision"], self.base_revision)
        self.assertEqual(
            {stage: status["stages"][stage]["status"] for stage in STAGES},
            {stage: "passed" for stage in STAGES},
        )
        review_sessions = [status["stages"][stage]["review"]["session_id"] for stage in STAGES]
        self.assertEqual(len(set(review_sessions)), len(STAGES))
        agent_sessions = [session_id for _stage, _role, session_id in self.agents.calls]
        self.assertEqual(len(set(agent_sessions)), len(agent_sessions))

        branch_record = status["branch"]
        review_branch = branch_record["name"]
        review_commit = branch_record["commit"]
        self.assertEqual(review_branch, f"factory/{run_id}")
        self.assertEqual(self.git_text("rev-parse", f"{review_branch}^"), self.base_revision)
        ancestry = subprocess.run(
            ["git", "-C", str(self.repo_root), "merge-base", "--is-ancestor", self.base_revision, review_commit],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertEqual(ancestry.returncode, 0, ancestry.stderr.decode("utf-8", "replace"))
        self.assertEqual(
            self.git_text("show", f"{review_branch}:index.html"),
            (
                "<!doctype html>\n<html><head><title>Checkout</title></head>\n"
                "<body><h1>Checkout</h1><p id=\"review-status\">"
                "Factory review complete.</p></body></html>"
            ),
        )

        factory = self.factories[0]
        state = factory.store.load(run_id)
        self.assertEqual(
            state["stages"]["spec"]["artifact"]["operator_scenario_sha256"],
            self.holdout["sha256"],
        )
        for stage in ("preview", "verify"):
            artifact = state["stages"][stage]["artifact"]
            self.assertEqual(artifact["operator_scenario_sha256"], self.holdout["sha256"])
            self.assertEqual(
                [item["id"] for item in artifact["operator_scenario_checks"]],
                ["external-checkout"],
            )
            self.assertTrue(all(item["passed"] for item in artifact["operator_scenario_checks"]))

        receipt_path = self.root / "verification-receipt.json"
        receipt_code, receipt_output, receipt_stderr = self.run_cli(
            [
                "delivery",
                "receipt",
                "--repo",
                str(self.repo_root),
                "--run",
                run_id,
                "--holdout-scenario",
                str(self.holdout_path),
            ],
            self.factory_builder,
        )
        self.assertEqual((receipt_code, receipt_stderr), (0, ""))
        receipt = receipt_output
        self.assertEqual(
            receipt["identity"]["operator_scenario_sha256"], self.holdout["sha256"]
        )
        self.assertIn(
            {"kind": "operator_scenario", "id": "external-checkout", "passed": True},
            receipt["verification"]["checks"],
        )
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        verify_code, verify_output, verify_stderr = self.run_cli(
            [
                "delivery",
                "verify",
                "--repo",
                str(self.repo_root),
                "--run",
                run_id,
                "--receipt",
                str(receipt_path),
                "--holdout-scenario",
                str(self.holdout_path),
            ],
            self.factory_builder,
        )
        self.assertEqual((verify_code, verify_stderr), (0, ""))
        self.assertEqual(verify_output["trust"], "local_integrity_only")

        query_code, query_result, query_stderr = self.run_cli(
            [
                "graph",
                "query",
                "docs/acceptance.md",
                "--repo",
                str(self.repo_root),
                "--run",
                run_id,
            ],
            self.factory_builder,
        )
        self.assertEqual(query_code, 0, query_stderr)
        self.assertEqual(query_stderr, "")
        query = query_result["query"]
        self.assertEqual(query["revision"], self.base_revision)
        doc_edges = [
            edge
            for hit in query["hits"]
            for edge in hit["edges"]
            if edge["kind"] == "documents"
            and edge["evidence"]["path"] == "README.md"
        ]
        self.assertTrue(doc_edges)
        self.assertTrue(
            any(
                edge["target"] == "file:docs/acceptance.md"
                and edge["revision"] == self.base_revision
                and edge["evidence"]["revision"] == self.base_revision
                and edge["evidence"]["line"] == 3
                for edge in doc_edges
            ),
            doc_edges,
        )

        factory = self.factories[0]
        previewed = factory.store.get_artifact(run_id, "preview")
        verified = factory.store.get_artifact(run_id, "verify")
        checked = {item["id"]: item for item in verified["checks"]}
        self.assertEqual(
            {identifier: checked[identifier]["category"] for identifier in checked},
            {
                "html-structure": "static",
                "visible-message": "acceptance",
                "no-active-content": "red_team",
            },
        )
        self.assertTrue(all(item["passed"] is True for item in checked.values()))
        self.assertRegex(previewed["health"]["image_id"], _IMAGE_ID_RE)

        report_path = Path(status["report_path"])
        report = report_path.read_text(encoding="utf-8")
        self.assertTrue(report_path.is_file())
        self.assertIn("# Factory Report", report)
        self.assertIn("Issue source: fixture (read-only)", report)
        self.assertIn(review_commit, report)
        self.assertIn("visible-message", report)
        self.assertIn("| no-active-content | red_team | PASS |", report)

        self.assertEqual(len(deployments), 2, "preview and verify each use a real Docker deployment")
        self.assertEqual(
            {deployment.health["image_id"] for deployment in deployments},
            {previewed["health"]["image_id"]},
        )
        for deployment in deployments:
            self.assertRegex(deployment.health["image_id"], _IMAGE_ID_RE)
            self.assertEqual(deployment.cleanup_status["status"], "removed")


class IssueTriageAdapterCliTests(unittest.TestCase):
    """Exercise issue intake through the normal CLI and the real Codex adapter."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo_root = self.root / "synthetic-repo"
        self.repo_root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.email", "factory-triage@example.invalid")
        self.git("config", "user.name", "Factory Triage Fixture")
        (self.repo_root / "index.html").write_text(
            "<!doctype html>\n<html><body><h1>Fixture</h1></body></html>\n",
            encoding="utf-8",
        )
        self.git("add", "index.html")
        self.git("commit", "-m", "create synthetic issue triage fixture")
        self.issue_fixture = self.root / "issue.json"
        self.issue_fixture.write_text(
            json.dumps(
                {
                    "number": 1,
                    "title": "Add a visible review message",
                    "body": "Show a visible review completion message on the checkout page.",
                    "state": "OPEN",
                    "url": "https://github.com/example/project/issues/1",
                    "repository": "example/project",
                }
            ),
            encoding="utf-8",
        )

    def git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(self.repo_root), *args],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def run_cli(self, mode: str):
        process_calls: list[tuple[str, str, float | None, str | None]] = []
        response_contracts: list[dict[str, object]] = []
        issue_runtime_records: list[dict[str, object]] = []
        synthetic_agents = E2EFixtureAgents()
        factories: list[Factory] = []

        if mode in {"canonical-dependency", "ambiguous-dependency", "hold-ambiguous-dependency"}:
            issue_snapshot = json.loads(self.issue_fixture.read_text(encoding="utf-8"))
            if mode == "canonical-dependency":
                issue_snapshot["body"] = "This change depends on Other/Repo#77."
            else:
                issue_snapshot["body"] = (
                    "Possible relation: other/repo#77. The prerequisite relationship is unclear."
                )
            self.issue_fixture.write_text(json.dumps(issue_snapshot), encoding="utf-8")

        def bounded_adapter(argv, *, cwd, environment, request, timeout_seconds=None):
            if argv[-1] == "--version":
                process_calls.append(("probe", "version", timeout_seconds, None))
                return 0, b"codex-cli 0.162.1\n", b""
            if argv[-2:] == ["features", "list"]:
                process_calls.append(("probe", "features", timeout_seconds, None))
                return (
                    0,
                    b"apps stable false\nmemories stable false\nplugins stable false\n"
                    b"request_permissions_tool under development false\n"
                    b"shell_tool stable false\nmulti_agent stable false\n",
                    b"",
                )
            if argv[1:3] == ["exec", "--help"]:
                process_calls.append(("probe", "exec-help", timeout_seconds, None))
                return (
                    0,
                    b"--ephemeral --ignore-user-config --ignore-rules --output-schema "
                    b"--json --disable --skip-git-repo-check",
                    b"",
                )

            envelope = json.loads(request.decode("utf-8"))
            request_body = envelope["request"]
            stage = request_body["stage"]
            role = request_body["role"]
            call_index = sum(1 for item in process_calls if item[0] == stage)
            if stage != "issue_triage":
                raise AssertionError(f"unexpected real adapter stage: {stage}")
            schema_path = Path(argv[argv.index("--output-schema") + 1])
            response_contracts.append(
                {
                    "role": role,
                    "instructions": request_body["instructions"],
                    "data": request_body["data"],
                    "schema": json.loads(schema_path.read_text(encoding="utf-8")),
                }
            )
            if role == "worker":
                session_id = "synthetic-issue-triage-worker"
                decision_outcome = "hold" if mode == "hold-ambiguous-dependency" else "adopt"
                dependencies = (
                    ["Other/Repo#77"]
                    if mode == "canonical-dependency"
                    else ["other/repo#77"]
                    if mode == "ambiguous-dependency"
                    else ["other#77"]
                    if mode == "malformed-dependency"
                    else ["other/repo#77"]
                    if mode == "unsupported-canonical-dependency"
                    else []
                )
                response = {
                    "decision": decision_outcome,
                    "rationale": (
                        "The selected issue leaves the prerequisite unclear."
                        if mode == "hold-ambiguous-dependency"
                        else "The fixture issue has bounded, actionable acceptance scope."
                    ),
                    "reasons": ["The requested visible message is testable."],
                    "dependencies": dependencies,
                    "estimate_minutes": 30,
                    "reconsideration": "Revisit if the accepted issue scope changes.",
                }
            elif role == "reviewer":
                session_id = (
                    "synthetic-issue-triage-worker"
                    if mode == "same-session"
                    else "synthetic-issue-triage-reviewer"
                )
                response = {
                    "verdict": "BLOCK" if mode in {"block", "ambiguous-dependency"} else "PASS",
                    "decision": "hold" if mode == "hold-ambiguous-dependency" else "adopt",
                    "rationale": (
                        "The selected text does not establish the referenced prerequisite."
                        if mode == "ambiguous-dependency"
                        else "The independent reviewer checked the bounded issue decision."
                    ),
                }
            else:
                raise AssertionError(f"unexpected issue triage role: {role}")
            process_calls.append((stage, role, timeout_seconds, session_id))
            output_path = Path(argv[argv.index("-o") + 1])
            output_path.write_text(json.dumps(response), encoding="utf-8")
            events = [
                {"type": "thread.started", "thread_id": session_id},
                {"type": "turn.started", "turn_id": f"turn-{call_index}"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": "fixture"}},
                {"type": "turn.completed", "turn_id": f"turn-{call_index}"},
            ]
            event_bytes = b"".join(
                json.dumps(event, separators=(",", ":")).encode("utf-8") + b"\n"
                for event in events
            )
            return 0, event_bytes, b""

        def factory_builder(repo, cli_agents, recipe):
            class RoutingAgents:
                def respond(self, stage, role, instructions, data, schema):
                    if stage == "issue_triage":
                        return cli_agents.respond(stage, role, instructions, data, schema)
                    return synthetic_agents.respond(stage, role, instructions, data, schema)

            factory = Factory(repo, RoutingAgents(), recipe=recipe)
            factories.append(factory)
            return factory

        original_respond = CodexAgents.respond

        def capture_runtime_record(instance, stage, role, instructions, data, schema):
            response, metadata = original_respond(
                instance, stage, role, instructions, data, schema
            )
            if stage == "issue_triage":
                issue_runtime_records.append(metadata.get("runtime_record"))
            return response, metadata

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(
                agent_adapter,
                "_minimal_environment",
                return_value=("/synthetic/codex", {"PATH": os.defpath, "HOME": str(self.root)}),
            ),
            patch.object(agent_adapter, "_run_bounded", side_effect=bounded_adapter),
            patch.object(CodexAgents, "respond", new=capture_runtime_record),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(
                [
                    "start",
                    "--repo",
                    str(self.repo_root),
                    "--issue",
                    "example/project#1",
                    "--issue-fixture",
                    str(self.issue_fixture),
                    "--through",
                    "requirements",
                    "--allow-model-data",
                ],
                factory_factory=factory_builder,
            )
        output = stdout.getvalue()
        result = json.loads(output) if output else None
        return {
            "code": code,
            "result": result,
            "stderr": stderr.getvalue(),
            "process_calls": process_calls,
            "response_contracts": response_contracts,
            "runtime_records": issue_runtime_records,
            "factory": factories[0],
            "synthetic_calls": synthetic_agents.calls,
        }

    def assert_triage_adapter_evidence(self, run) -> dict[str, object]:
        adapter_calls = [call for call in run["process_calls"] if call[0] == "issue_triage"]
        self.assertEqual([call[1] for call in adapter_calls], ["worker", "reviewer"])
        self.assertEqual([call[2] for call in adapter_calls], [1800.0, 1800.0])
        self.assertTrue(all(call[3] for call in adapter_calls))
        self.assertEqual(
            [call[1] for call in run["process_calls"] if call[0] == "probe"],
            ["version", "features", "exec-help", "version", "features", "exec-help"],
        )
        records = run["runtime_records"]
        self.assertEqual(len(records), 2)
        self.assertEqual(
            [(record["stage"], record["role"]) for record in records],
            [("issue_triage", "worker"), ("issue_triage", "reviewer")],
        )
        for record in records:
            self.assertEqual(record["requested"]["timeout_seconds"], 1800)
            self.assertEqual(record["effective"]["timeout_seconds"], 1800)
            self.assertEqual(record["observed"]["outcome"], "completed")

        factory = run["factory"]
        state = factory.store.load(run["result"]["run_id"])
        history = issue_intake.IssueIntakeStore(factory.repo.state_dir).decision_history(
            run["result"]["run_id"], state["issue_sha256"]
        )
        self.assertEqual(len(history["decisions"]), 1)
        return history["decisions"][0]

    def test_reviewed_adopt_records_both_runtime_calls_and_runs_requirements(self) -> None:
        run = self.run_cli("pass")
        self.assertEqual(run["code"], 0, run["stderr"])
        self.assertEqual(run["stderr"], "")
        result = run["result"]
        self.assertEqual(result["state"], "completed_through")
        self.assertEqual(result["completed_through"], "requirements")
        decision = self.assert_triage_adapter_evidence(run)
        self.assertEqual(decision["decision"], "adopt")
        self.assertEqual(decision["dependencies"], [])
        self.assertEqual(decision["status"], "reviewed")
        self.assertEqual(decision["review_verdict"], "PASS")
        self.assertIs(decision["review_match"], True)
        self.assertNotEqual(decision["worker_session_id"], decision["reviewer_session_id"])

        state = run["factory"].store.load(result["run_id"])
        self.assertEqual(state["stages"]["requirements"]["status"], "passed")
        status = run["factory"].status(result["run_id"])
        self.assertEqual(status["stages"]["requirements"]["review"]["verdict"], "PASS")
        self.assertEqual(state["stages"]["spec"]["status"], "pending")
        self.assertEqual(state["stages"]["implement"]["status"], "pending")
        self.assertIn(("requirements", "worker"), [call[:2] for call in run["synthetic_calls"]])
        self.assertIn(("requirements", "reviewer"), [call[:2] for call in run["synthetic_calls"]])

    def test_canonical_dependency_is_reviewed_with_exact_evidence_before_requirements(self) -> None:
        run = self.run_cli("canonical-dependency")
        self.assertEqual(run["code"], 0, run["stderr"])
        self.assertEqual(run["result"]["state"], "completed_through")
        decision = self.assert_triage_adapter_evidence(run)
        self.assertEqual(decision["dependencies"], ["other/repo#77"])
        self.assertEqual(decision["status"], "reviewed")
        worker_contract, reviewer_contract = run["response_contracts"]
        worker_description = worker_contract["schema"]["properties"]["dependencies"]["description"]
        self.assertIn("Use [] when there are no dependencies", worker_description)
        self.assertIn("join body segments", worker_description)
        self.assertIn("choose hold", worker_contract["instructions"])
        self.assertIn("BLOCK adoption", reviewer_contract["instructions"])
        self.assertEqual(reviewer_contract["role"], "reviewer")
        self.assertEqual(
            reviewer_contract["data"]["worker_decision"]["dependencies"],
            ["Other/Repo#77"],
        )
        state = run["factory"].store.load(run["result"]["run_id"])
        self.assertEqual(state["stages"]["requirements"]["status"], "passed")
        self.assertEqual(state["stages"]["implement"]["status"], "pending")

    def test_ambiguous_dependency_is_independently_blocked(self) -> None:
        run = self.run_cli("ambiguous-dependency")
        self.assertEqual(run["code"], 0, run["stderr"])
        self.assertEqual(run["result"]["state"], "paused_for_issue_decision")
        decision = self.assert_triage_adapter_evidence(run)
        self.assertEqual(decision["dependencies"], ["other/repo#77"])
        self.assertEqual(decision["status"], "provisional")
        self.assertEqual(decision["review_verdict"], "BLOCK")
        self.assertNotEqual(decision["worker_session_id"], decision["reviewer_session_id"])
        state = run["factory"].store.load(run["result"]["run_id"])
        self.assertEqual(state["stages"]["requirements"]["status"], "pending")
        self.assertEqual(state["stages"]["requirements"]["attempts"], 0)
        self.assertFalse(
            issue_intake.IssueIntakeStore(run["factory"].repo.state_dir).implementation_gate(
                run["result"]["run_id"], state["issue_sha256"]
            )["allowed"]
        )

    def test_unclear_dependency_uses_reviewed_hold_and_pauses(self) -> None:
        run = self.run_cli("hold-ambiguous-dependency")
        self.assertEqual(run["code"], 0, run["stderr"])
        self.assertEqual(run["result"]["state"], "paused_for_issue_decision")
        decision = self.assert_triage_adapter_evidence(run)
        self.assertEqual(decision["decision"], "hold")
        self.assertEqual(decision["dependencies"], [])
        self.assertEqual(decision["status"], "reviewed")
        self.assertEqual(decision["review_verdict"], "PASS")
        state = run["factory"].store.load(run["result"]["run_id"])
        self.assertEqual(state["stages"]["requirements"]["status"], "pending")
        self.assertEqual(state["stages"]["requirements"]["attempts"], 0)

    def test_malformed_or_unpinned_dependency_fails_closed_in_normal_cli(self) -> None:
        for mode in ("malformed-dependency", "unsupported-canonical-dependency"):
            with self.subTest(mode=mode):
                run = self.run_cli(mode)
                self.assertEqual(run["code"], 1)
                self.assertIsNone(run["result"])
                diagnostic = json.loads(run["stderr"])
                self.assertEqual(diagnostic["error"], "operation_failed")
                self.assertEqual(diagnostic["stage"], "requirements")
                self.assertEqual([call[1] for call in run["process_calls"] if call[0] == "issue_triage"], ["worker"])
                self.assertEqual(len(run["runtime_records"]), 1)
                self.assertFalse(
                    any(
                        call[0] in {"requirements", "spec", "implement"}
                        for call in run["synthetic_calls"]
                    )
                )
                factory = run["factory"]
                state = factory.store.load(diagnostic["run_id"])
                history = issue_intake.IssueIntakeStore(factory.repo.state_dir).decision_history(
                    diagnostic["run_id"], state["issue_sha256"]
                )
                self.assertEqual(history["decisions"], [])
                self.assertEqual(state["stages"]["requirements"]["status"], "pending")
                self.assertEqual(state["stages"]["requirements"]["attempts"], 0)
                self.assertFalse(
                    issue_intake.IssueIntakeStore(factory.repo.state_dir).implementation_gate(
                        diagnostic["run_id"], state["issue_sha256"]
                    )["allowed"]
                )

    def test_blocked_independent_review_pauses_before_requirements(self) -> None:
        run = self.run_cli("block")
        self.assertEqual(run["code"], 0, run["stderr"])
        self.assertEqual(run["stderr"], "")
        result = run["result"]
        self.assertEqual(result["state"], "paused_for_issue_decision")
        decision = self.assert_triage_adapter_evidence(run)
        self.assertEqual(decision["status"], "provisional")
        self.assertEqual(decision["review_verdict"], "BLOCK")
        self.assertNotEqual(decision["worker_session_id"], decision["reviewer_session_id"])
        state = run["factory"].store.load(result["run_id"])
        self.assertEqual(state["stages"]["requirements"]["status"], "pending")
        self.assertEqual(state["stages"]["requirements"]["attempts"], 0)
        self.assertEqual(state["stages"]["spec"]["attempts"], 0)
        self.assertFalse(any(call[0] in {"requirements", "spec", "implement"} for call in run["synthetic_calls"]))

    def test_same_session_review_pauses_before_requirements(self) -> None:
        run = self.run_cli("same-session")
        self.assertEqual(run["code"], 0, run["stderr"])
        self.assertEqual(run["stderr"], "")
        result = run["result"]
        self.assertEqual(result["state"], "paused_for_issue_decision")
        decision = self.assert_triage_adapter_evidence(run)
        self.assertEqual(decision["review_verdict"], "PASS")
        self.assertEqual(decision["status"], "provisional")
        self.assertIs(decision["review_match"], False)
        self.assertEqual(decision["worker_session_id"], decision["reviewer_session_id"])
        state = run["factory"].store.load(result["run_id"])
        self.assertEqual(state["stages"]["requirements"]["status"], "pending")
        self.assertEqual(state["stages"]["requirements"]["attempts"], 0)
        self.assertEqual(state["stages"]["spec"]["attempts"], 0)
        self.assertFalse(any(call[0] in {"requirements", "spec", "implement"} for call in run["synthetic_calls"]))


class QueueAcceptanceAgents:
    def __init__(self):
        self.calls = []
        self.on_review = None

    def respond(self, stage, role, instructions, data, schema):
        session = f"queue-fixture-{len(self.calls) + 1}"
        self.calls.append((stage, role, session))
        meta = {"session_id": session, "requested_model": "fixture", "requested_effort": "deterministic"}
        if stage == "issue_triage":
            issue = data["issue"] if role == "worker" else data["triage_input"]["issue"]
            outcome = "hold" if issue["number"] == 1 else "adopt"
            if role == "worker":
                return {"decision": outcome, "rationale": "Synthetic bounded issue.",
                        "reasons": ["Fixture evidence."], "dependencies": [],
                        "estimate_minutes": 30, "reconsideration": "Review if scope changes."}, meta
            return {"verdict": "PASS", "decision": outcome, "rationale": "Independent fixture review."}, meta
        if role == "reviewer":
            if self.on_review:
                self.on_review(stage)
            blocked = stage == "requirements" and getattr(self, "block_requirements", False)
            response = {"verdict": "BLOCK" if blocked else "PASS",
                        "evidence": ["Independent fixture review."],
                        "reason_code": "requirement_mismatch" if blocked else "none",
                        "feedback_ids": ["REQ-001"] if blocked else []}
            if "repair_findings" in schema.get("properties", {}):
                response["repair_findings"] = []
            return response, meta
        if stage == "requirements":
            return {"summary": "Update the checkout heading.",
                    "requirements": [{"id": "REQ-001", "text": "Update the checkout heading.",
                                      "source": "issue", "evidence_paths": ["index.html"]}],
                    "open_questions": [], "assumptions": [], "clarification_resolutions": [], "unverified_statements": []}, meta
        raise AssertionError(f"Unexpected worker stage {stage}")


def queue_acceptance_dispatch_process(repo, auth, barrier, results):
    with (
        patch("factory.cli.create_agents", return_value=QueueAcceptanceAgents()),
        patch.dict(os.environ, {"FACTORY_AUTH_DIR": auth}),
    ):
        barrier.wait(timeout=20)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["queue", "run", "--repo", repo, "--allow-model-data"])
        results.put((code, err.getvalue()))


class QueueAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("remote", "add", "origin", "https://github.com/example/project.git")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.repo / "index.html").write_text("<h1>Checkout</h1>\n")
        (self.repo / "README.md").write_text("# Synthetic checkout\n")
        self.git("add", "index.html", "README.md")
        self.git("commit", "-m", "Fixture")
        self.agents = QueueAcceptanceAgents()
        p = patch("factory.cli.create_agents", return_value=self.agents)
        p.start()
        self.addCleanup(p.stop)
        p = patch.dict(os.environ, {"FACTORY_AUTH_DIR": str(self.root / "auth")})
        p.start()
        self.addCleanup(p.stop)
        p = patch("factory.workflow._default_snapshot_root", return_value=self.root / "snapshots")
        p.start()
        self.addCleanup(p.stop)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout

    def command(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        return code, json.loads(out.getvalue()) if out.getvalue() else None, err.getvalue()

    def add(self, number, *extra):
        fixture = self.root / f"issue-{number}.json"
        fixture.write_text(json.dumps({"number": number, "title": "Update checkout heading",
            "body": "Update the checkout heading.", "state": "OPEN",
            "url": f"https://github.com/example/project/issues/{number}",
            "repository": "example/project"}))
        code, result, err = self.command("queue", "add", "--repo", str(self.repo),
            "--issue", f"example/project#{number}", "--issue-fixture", str(fixture), *extra)
        self.assertEqual((code, err), (0, ""))
        return result["queue"]

    def run_queue(self, *args):
        code, result, err = self.command("queue", "run", "--repo", str(self.repo), *args)
        self.assertEqual((code, err), (0, ""))
        return result["queue"]

    def test_independent_work_continues_after_hold_and_dependency_waits(self):
        for number in (1, 2):
            self.add(number)
        self.add(3, "--depends-on", "example/project#1")
        with self.assertRaises(SystemExit) as rejected:
            self.command("queue", "run", "--repo", str(self.repo))
        self.assertNotEqual(rejected.exception.code, 0)
        self.assertEqual(self.agents.calls, [])
        rows = self.run_queue("--allow-model-data", "--batch", "3")
        by_id = {r["issue"]: r for r in rows}
        self.assertEqual(by_id["example/project#1"]["status"], "held", rows)
        self.assertEqual(by_id["example/project#2"]["status"], "done", rows)
        self.assertEqual(by_id["example/project#3"]["status"], "queued", rows)
        store = Store(Repository(self.repo).state_dir)
        run_id = by_id["example/project#2"]["run_id"]
        state = store.load(run_id)
        self.assertEqual(state["stages"]["requirements"]["status"], "passed")
        self.assertEqual(state["stages"]["requirements"]["history"][-1]["reviewer_verdict"], "PASS")
        self.assertEqual([role for stage, role, _ in self.agents.calls if stage == "issue_triage"],
                         ["worker", "reviewer", "worker", "reviewer"])
        before = list(self.agents.calls)
        again = self.run_queue("--allow-model-data", "--batch", "3")
        self.assertEqual(self.agents.calls, before)
        self.assertEqual(again, rows)

    def test_independent_block_stops_without_approval_or_relaunch(self):
        self.agents.block_requirements = True
        self.add(2)
        rows = self.run_queue("--allow-model-data", "--batch", "2")
        self.assertEqual(rows[0]["status"], "held", rows)
        state = Store(Repository(self.repo).state_dir).load(rows[0]["run_id"])
        self.assertNotEqual(state["stages"]["requirements"]["status"], "passed")
        # Automatic repair made one more attempt, which was the same artifact, and stopped.
        history = state["stages"]["requirements"]["history"]
        self.assertEqual(rows[0]["reason"], "auto_repair_same_artifact", rows)
        self.assertEqual(history[0]["reviewer_verdict"], "BLOCK")
        self.assertEqual(history[0]["stop_source"], "reviewer_only")
        self.assertEqual([entry["status"] for entry in history], ["blocked", "failed"])
        before = list(self.agents.calls)
        self.run_queue("--allow-model-data")
        self.assertEqual(self.agents.calls, before)

    def test_concurrent_dispatch_does_not_duplicate_a_run(self):
        self.add(2)
        context = multiprocessing.get_context("spawn")
        barrier, results = context.Barrier(2), context.Queue()
        processes = [context.Process(target=queue_acceptance_dispatch_process,
            args=(str(self.repo), str(self.root / "auth"), barrier, results)) for _ in range(2)]
        for process in processes:
            process.start()
        try:
            for process in processes:
                process.join(timeout=30)
                self.assertFalse(process.is_alive())
                self.assertEqual(process.exitcode, 0)
            self.assertEqual([results.get(timeout=5) for _ in processes], [(0, ""), (0, "")])
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join()
            results.close()
        code, result, err = self.command("queue", "list", "--repo", str(self.repo))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(len(result["queue"]), 1)
        row = result["queue"][0]
        self.assertEqual((row["status"], row["attempts"]), ("done", 1), row)
        self.assertEqual(Store(Repository(self.repo).state_dir).load(row["run_id"])
                         ["stages"]["requirements"]["status"], "passed")

    def test_explicit_operator_gate_cannot_be_approved_by_queue(self):
        self.add(2, "--through", "spec")
        def require_gate(stage):
            if stage == "graph":
                code, result, err = self.command("queue", "list", "--repo", str(self.repo))
                self.assertEqual((code, err), (0, ""))
                run_id = result["queue"][0]["run_id"]
                code, result, err = self.command("approval", "require", "--repo", str(self.repo),
                                                 "--run", run_id, "--stage", "requirements")
                self.assertEqual((code, err), (0, ""))
        self.agents.on_review = require_gate
        rows = self.run_queue("--allow-model-data")
        self.assertEqual(rows[0]["status"], "held", rows)
        store = Store(Repository(self.repo).state_dir)
        state = store.load(rows[0]["run_id"])
        self.assertEqual(rows[0]["reason"], "approval_pending")
        self.assertEqual(state["stages"]["requirements"]["status"], "passed")
        self.assertEqual(store.operator_approval_status(state, "requirements"), "pending")
        self.assertTrue(any(stage == "requirements" for stage, _, _ in self.agents.calls))
        self.assertFalse(any(stage == "spec" for stage, _, _ in self.agents.calls))
        self.assertNotEqual(state["stages"]["spec"]["status"], "passed")
        self.assertEqual(state["stages"]["spec"]["status"], "pending")


if __name__ == "__main__":
    unittest.main()
