import json
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import workflow
from factory.sources import Repository
from factory.state import STAGES, StateError
from factory.workflow import Factory, WorkflowError


_IMAGE_ID = "sha256:" + "a" * 64


def recipe(*, include_red_team=True):
    checks = [
        {
            "id": "html-structure",
            "category": "static",
            "description": "Check the exported HTML structure.",
            "argv": ["python3", "-I", "-c", "pass"],
        },
        {
            "id": "review-heading",
            "category": "acceptance",
            "description": "Check the approved heading change.",
            "argv": ["python3", "-I", "-c", "pass"],
        },
    ]
    if include_red_team:
        checks.append(
            {
                "id": "missing-page",
                "category": "red_team",
                "description": "Check that missing pages stay unavailable.",
                "argv": ["python3", "-I", "-c", "pass"],
            }
        )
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
        "checks": checks,
    }


class FixtureAgents:
    def __init__(self, *, block_once=None):
        self.calls = []
        self.block_once = set(block_once or ())
        self.blocked = set()
        self.sequence = 0

    def respond(self, stage, role, instructions, data, schema):
        self.sequence += 1
        session = f"fixture-session-{self.sequence}"
        self.calls.append(
            {
                "stage": stage,
                "role": role,
                "instructions": instructions,
                "data": data,
                "schema": schema,
                "session_id": session,
            }
        )
        metadata = {
            "session_id": session,
            "requested_model": "gpt-6-luna",
            "requested_effort": "max",
        }
        if role == "reviewer":
            if stage in self.block_once and stage not in self.blocked:
                self.blocked.add(stage)
                return (
                    {
                        "verdict": "BLOCK",
                        "evidence": ["The requirement artifact needs revision."],
                        "reason_code": "requirement_mismatch",
                        "feedback_ids": ["REQ-001"],
                    },
                    metadata,
                )
            return (
                {
                    "verdict": "PASS",
                    "evidence": ["The pinned artifact and its evidence IDs were checked."],
                    "reason_code": "none",
                    "feedback_ids": [],
                },
                metadata,
            )
        if stage == "requirements":
            return (
                {
                    "summary": "Update the visible checkout heading.",
                    "requirements": [
                        {
                            "id": "REQ-001",
                            "text": "Change the checkout page heading.",
                            "source": "issue",
                            "evidence_paths": ["index.html"],
                        }
                    ],
                    "open_questions": [],
                },
                metadata,
            )
        if stage == "spec":
            return (
                {
                    "summary": "The heading text changes on the checkout page.",
                    "criteria": [
                        {
                            "id": "AC-001",
                            "requirement_id": "REQ-001",
                            "given": "The checkout page is loaded.",
                            "when": "The page is rendered.",
                            "then": "The approved checkout heading is visible.",
                            "check_ids": ["review-heading"],
                        }
                    ],
                    "lean": {
                        "decision": "not_applicable",
                        "property": "No nontrivial state invariant is introduced.",
                        "rationale": "This scoped change replaces static page text.",
                        "scope": "The visible text in index.html.",
                    },
                },
                metadata,
            )
        if stage == "implement":
            return (
                {
                    "summary": "Update the checkout page heading.",
                    "edits": [{"path": "index.html", "content": "<h1>Checkout review</h1>\n"}],
                },
                metadata,
            )
        raise AssertionError(f"Unexpected worker stage: {stage}")


class _DeadThread:
    @staticmethod
    def is_alive():
        return False


class FakeDeployment:
    checks_pass = True
    instances = []

    def __init__(self, snapshot, recipe_value):
        self.snapshot = Path(snapshot)
        self.recipe = recipe_value
        self.health = {
            "status": "healthy",
            "image": recipe_value["image"],
            "image_id": _IMAGE_ID,
            "docker_context": "default",
            "http_status": 200,
        }
        self._proxy_thread = _DeadThread()
        self.proxy_stopped = False
        self.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc, _traceback):
        return False

    def start_proxy(self, _port=0):
        return "http://127.0.0.1:41999/"

    def stop_proxy(self):
        self.proxy_stopped = True

    def run_checks(self):
        return [
            {
                "id": item["id"],
                "category": item["category"],
                "description": item["description"],
                "argv": list(item["argv"]),
                "exit_code": 0 if self.checks_pass else 1,
                "timed_out": False,
                "duration_seconds": 0.01,
                "passed": self.checks_pass,
                "stdout_bytes": 0,
                "stderr_bytes": 0,
                "stdout_truncated": False,
                "stderr_truncated": False,
            }
            for item in self.recipe["checks"]
        ]


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        FakeDeployment.instances = []
        FakeDeployment.checks_pass = True
        self.preview_patch = patch("factory.workflow.preview.deployment", FakeDeployment)
        self.preview_patch.start()
        self.addCleanup(self.preview_patch.stop)
        self.root = Path(self.temporary.name)
        self.repo_root = self.root / "repo"
        self.repo_root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.email", "factory-tests@example.invalid")
        self.git("config", "user.name", "Factory Tests")
        (self.repo_root / "index.html").write_text("<h1>Checkout</h1>\n", encoding="utf-8")
        (self.repo_root / "README.md").write_text(
            "A checkout page fixture for the workflow.\n", encoding="utf-8"
        )
        self.git("add", "index.html", "README.md")
        self.git("commit", "-m", "initial fixture")
        self.repo = Repository(self.repo_root)
        self.fixture = self.root / "issue.json"
        self.write_issue()
        self.agent = FixtureAgents()
        self.factory = Factory(self.repo, self.agent, recipe())

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo_root), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )

    def git_text(self, *args):
        return self.git(*args).stdout.decode("utf-8", "strict").strip()

    def write_issue(self, *, body="Please change the heading shown on the checkout page."):
        self.fixture.write_text(
            json.dumps(
                {
                    "number": 7,
                    "title": "Update the checkout heading",
                    "body": body,
                    "state": "OPEN",
                    "url": "https://github.com/example/project/issues/7",
                    "repository": "example/project",
                }
            ),
            encoding="utf-8",
        )

    def run_before_issue(self, run_id):
        self.factory.run_stage(run_id, "analyze")
        self.factory.run_stage(run_id, "graph")

    def run_through_implementation(self, run_id):
        self.run_before_issue(run_id)
        self.factory.bind_issue(run_id, "example/project#7", self.fixture)
        for stage in ("requirements", "spec", "implement"):
            self.factory.run_stage(run_id, stage)

    def test_full_reviewed_run_saves_safe_report_and_serves_verified_snapshot(self):
        run_id = self.factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            self.factory.run_stage(run_id, "analyze")
            self.factory.run_stage(run_id, "graph")

            with self.assertRaisesRegex(StateError, "issue"):
                self.factory.run_stage(run_id, "requirements")
            self.factory.bind_issue(run_id, "example/project#7", self.fixture)
            for stage in STAGES[2:]:
                self.factory.run_stage(run_id, stage)

            state = self.factory.store.load(run_id)
            self.assertEqual(
                {stage: state["stages"][stage]["status"] for stage in STAGES},
                {stage: "passed" for stage in STAGES},
            )
            self.assertEqual(len({review["session_id"] for review in state["reviews"].values()}), len(STAGES))
            self.assertEqual(self.git_text("rev-parse", "HEAD"), self.repo.revision)
            branch_record = state["stages"]["preview"]["artifact"]
            self.assertEqual(
                self.git_text("rev-parse", f"refs/heads/{branch_record['branch']}^"),
                self.repo.revision,
            )
            self.assertEqual(
                self.git_text("show", f"{branch_record['branch']}:index.html"),
                "<h1>Checkout review</h1>",
            )
            self.assertEqual(
                {item["category"] for item in state["stages"]["verify"]["artifact"]["checks"]},
                {"static", "acceptance", "red_team"},
            )

            req_review = next(
                call for call in self.agent.calls
                if call["stage"] == "requirements" and call["role"] == "reviewer"
            )
            self.assertIn("Please change the heading", req_review["data"]["prerequisites"]["issue"]["body_excerpt"])
            self.assertTrue(req_review["data"]["prerequisites"]["pinned_source_files"])
            spec_review = next(
                call for call in self.agent.calls
                if call["stage"] == "spec" and call["role"] == "reviewer"
            )
            self.assertEqual(
                spec_review["data"]["prerequisites"]["approved_requirements"]["requirements"][0]["id"],
                "REQ-001",
            )
            implement_review = next(
                call for call in self.agent.calls
                if call["stage"] == "implement" and call["role"] == "reviewer"
            )
            self.assertEqual(
                implement_review["data"]["prerequisites"]["approved_specification"]["criteria"][0]["id"],
                "AC-001",
            )
            preview_review = next(
                call for call in self.agent.calls
                if call["stage"] == "preview" and call["role"] == "reviewer"
            )
            self.assertIn(
                "<h1>Checkout review</h1>",
                preview_review["data"]["prerequisites"]["approved_implementation"]["edits"][0]["content"],
            )

            report_path = self.factory.store.run_dir(run_id) / "report.md"
            report = report_path.read_text(encoding="utf-8")
            self.assertIn(branch_record["commit"], report)
            self.assertIn("Update the checkout page heading.", report)
            self.assertIn("review-heading", report)
            self.assertIn("http://127.0.0.1:41999/", report)
            self.assertIn(f"factory serve --repo . --run {run_id}", report)
            self.assertIn("Evidence digests", report)
            self.assertNotIn("Please change the heading shown", report)
            self.assertNotIn("<h1>Checkout review</h1>", report)
            self.assertNotIn("UNREVIEWED", report)

            status_json = json.dumps(self.factory.status(run_id), ensure_ascii=False)
            self.assertNotIn("body_excerpt", status_json)
            self.assertNotIn("Please change the heading", status_json)
            self.assertNotIn("<h1>", status_json)
            self.assertEqual(self.factory.query(run_id, "index.html")["revision"], self.repo.revision)

            verified_deployments = list(FakeDeployment.instances)
            self.assertTrue(
                any(item.recipe["image"] == _IMAGE_ID for item in verified_deployments),
                "verify should replay the immutable image ID",
            )
            FakeDeployment.instances = []
            with patch("factory.workflow.preview.deployment", FakeDeployment):
                with patch("sys.stderr", new=io.StringIO()):
                    served = self.factory.serve(run_id, port=0)
            self.assertEqual(served["status"], "stopped")
            self.assertTrue(served["active_while_command_ran"])
            self.assertEqual(FakeDeployment.instances[0].recipe["image"], _IMAGE_ID)
            self.assertTrue(all(item.proxy_stopped for item in FakeDeployment.instances))

    def test_worker_retry_gets_safe_review_feedback_and_fresh_reviewer(self):
        agent = FixtureAgents(block_once={"requirements"})
        factory = Factory(self.repo, agent, recipe())
        run_id = factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            factory.run_stage(run_id, "analyze")
            factory.run_stage(run_id, "graph")
            factory.bind_issue(run_id, "example/project#7", self.fixture)
            with self.assertRaisesRegex(StateError, "blocked by review"):
                factory.run_stage(run_id, "requirements")
            result = factory.run_stage(run_id, "requirements")
        self.assertEqual(result["requirements"][0]["id"], "REQ-001")
        worker_calls = [
            call for call in agent.calls
            if call["stage"] == "requirements" and call["role"] == "worker"
        ]
        self.assertIsNone(worker_calls[0]["data"]["prior_attempt_feedback"])
        self.assertEqual(
            worker_calls[1]["data"]["prior_attempt_feedback"],
            {
                "attempt": 1,
                "reason_code": "requirement_mismatch",
                "feedback_ids": ["REQ-001"],
                "failed_check_ids": [],
            },
        )
        state = factory.store.load(run_id)
        self.assertEqual(state["stages"]["requirements"]["attempts"], 2)
        self.assertEqual(state["reviews"]["requirements"]["reason_code"], "none")

    def test_stage_gates_wrong_branch_sha_and_snapshot_orphan_retry(self):
        run_id = self.factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            self.run_before_issue(run_id)
            self.factory.bind_issue(run_id, "example/project#7", self.fixture)
            self.factory.run_stage(run_id, "requirements")
            self.factory.run_stage(run_id, "spec")
            with self.assertRaises(StateError):
                self.factory.run_stage(run_id, "preview")
            self.factory.run_stage(run_id, "implement")

            parent = self.factory._snapshot_parent(run_id)
            orphan = parent / "snapshot-1-deadbeefcafe"
            orphan.mkdir()
            (orphan / "orphan.txt").write_text("leave unknown crash output untouched", encoding="utf-8")

            bad_result = {
                "branch": f"factory/{run_id}",
                "commit": "b" * 40,
                "revision": "f" * 40,
                "tree": "c" * 40,
                "edits": [],
                "deleted_paths": [],
            }
            with patch.object(workflow.branch, "create_review_branch", return_value=bad_result):
                with patch.object(workflow.branch, "export_snapshot") as export:
                    with self.assertRaisesRegex(StateError, "pinned source revision"):
                        self.factory.run_stage(run_id, "preview")
                    export.assert_not_called()
            self.assertEqual(self.factory.store.load(run_id)["stages"]["preview"]["status"], "failed")

            FakeDeployment.instances = []
            with patch("factory.workflow.preview.deployment", FakeDeployment):
                artifact = self.factory.run_stage(run_id, "preview")
            self.assertTrue(orphan.exists())
            self.assertNotEqual(Path(artifact["snapshot_path"]).name, orphan.name)

    def test_deterministic_test_failure_blocks_reviewer_pass_and_retry_reuses_branch(self):
        run_id = self.factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            self.run_through_implementation(run_id)
            with patch("factory.workflow.preview.deployment", FakeDeployment):
                self.factory.run_stage(run_id, "preview")
                FakeDeployment.checks_pass = False
                try:
                    with self.assertRaisesRegex(StateError, "blocked by review"):
                        self.factory.run_stage(run_id, "verify")
                    failed = self.factory.store.load(run_id)
                    self.assertEqual(failed["reviews"]["verify"]["verdict"], "BLOCK")
                    self.assertEqual(failed["reviews"]["verify"]["reason_code"], "failed_check")
                    self.assertIn("test:review-heading", failed["reviews"]["verify"]["feedback_ids"])
                    self.assertFalse(
                        next(
                            item for item in failed["checks"]["verify"]
                            if item["id"] == "test:review-heading"
                        )["passed"]
                    )
                finally:
                    FakeDeployment.checks_pass = True
                self.factory.run_stage(run_id, "verify")
            state = self.factory.store.load(run_id)
            self.assertEqual(state["stages"]["verify"]["status"], "passed")
            self.assertEqual(
                self.git_text("for-each-ref", "--format=%(refname)", f"refs/heads/factory/{run_id}"),
                f"refs/heads/factory/{run_id}",
            )

    def test_blocked_preview_review_removes_only_its_candidate_and_retry_reuses_branch(self):
        agent = FixtureAgents(block_once={"preview"})
        factory = Factory(self.repo, agent, recipe())
        run_id = factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            factory.run_stage(run_id, "analyze")
            factory.run_stage(run_id, "graph")
            factory.bind_issue(run_id, "example/project#7", self.fixture)
            for stage in ("requirements", "spec", "implement"):
                factory.run_stage(run_id, stage)
            parent = factory._snapshot_parent(run_id)
            FakeDeployment.instances = []
            with patch("factory.workflow.preview.deployment", FakeDeployment):
                with self.assertRaisesRegex(StateError, "blocked by review"):
                    factory.run_stage(run_id, "preview")
                self.assertFalse(list(parent.glob("snapshot-*")))
                passed = factory.run_stage(run_id, "preview")
        self.assertEqual(passed["branch"], f"factory/{run_id}")
        self.assertTrue(Path(passed["snapshot_path"]).is_dir())
        state = factory.store.load(run_id)
        self.assertEqual(
            [item["status"] for item in state["stages"]["preview"]["history"]],
            ["blocked", "passed"],
        )
        self.assertEqual(
            self.git_text("for-each-ref", "--format=%(refname)", f"refs/heads/factory/{run_id}"),
            f"refs/heads/factory/{run_id}",
        )

    def test_missing_recipe_category_stops_before_branch_or_deploy(self):
        incomplete = Factory(self.repo, FixtureAgents(), recipe(include_red_team=False))
        run_id = incomplete.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            incomplete.run_stage(run_id, "analyze")
            incomplete.run_stage(run_id, "graph")
            incomplete.bind_issue(run_id, "example/project#7", self.fixture)
            for stage in ("requirements", "spec", "implement"):
                incomplete.run_stage(run_id, stage)
            with patch.object(workflow.branch, "create_review_branch") as create_branch:
                with self.assertRaisesRegex(StateError, "static, acceptance, and red_team"):
                    incomplete.run_stage(run_id, "preview")
                create_branch.assert_not_called()

    def test_obvious_issue_credential_is_blocked_before_persistence(self):
        self.write_issue(body=f"do not persist ghp_{'A' * 35}")
        run_id = self.factory.new_run()
        with self.assertRaisesRegex(WorkflowError, "credential-like"):
            self.factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.assertIsNone(self.factory.store.load(run_id)["issue"])


if __name__ == "__main__":
    unittest.main()
