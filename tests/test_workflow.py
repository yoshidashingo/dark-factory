import json
import io
import contextlib
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from factory import cli, workflow
from factory import self_host
from factory import runtime_profile
from factory.agents import AgentError, AgentResponseContractError, AgentTimeoutError
from factory import state as state_module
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
            "regression_paths": ["index.html"],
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


def analysis_artifact(revision, *, paths=None, omitted=0):
    paths = paths or [f"src/module_{index:02}.py" for index in range(34)]
    files = []
    for index, path in enumerate(paths):
        excerpt = f"source {index}"
        files.append(
            {
                "path": path,
                "blob": f"{index + 1:040x}",
                "size": len(excerpt),
                "excerpt": excerpt,
                "excerpt_truncated": False,
                "excerpt_lines": 1,
            }
        )
    tracked = len(files) + omitted
    return {
        "revision": revision,
        "files": files,
        "summary": {
            "tracked_entries": tracked,
            "included_files": len(files),
            "omitted_files": omitted,
            "omissions": {"non_regular_file": omitted} if omitted else {},
            "omission_details": [],
            "omission_details_truncated": omitted,
            "scanned_blob_bytes": sum(item["size"] for item in files),
            "included_text_bytes": sum(item["size"] for item in files),
            "truncated_excerpts": 0,
            "caps": {
                "source_files": workflow.sources.MAX_SOURCE_FILES,
                "blob_bytes": workflow.sources.MAX_BLOB_BYTES,
                "total_bytes": workflow.sources.MAX_TOTAL_BYTES,
                "excerpt_chars": workflow.sources.MAX_EXCERPT_CHARS,
            },
        },
        "path_validation": {
            "revision": revision,
            "path_count": tracked,
            "valid": True,
            "violations": [],
            "collisions": [],
        },
        "producer": {"kind": "deterministic_source", "operation": "analyze"},
    }


class FixtureAgents:
    def __init__(self, *, block_once=None):
        self.calls = []
        self.block_once = set(block_once or ())
        self.blocked = set()
        self.sequence = 0

    def respond(self, stage, role, instructions, data, schema):
        source_path = getattr(self, "scoped_source_path", "index.html")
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
        if stage == "issue_triage":
            if role == "worker":
                return (
                    {
                        "decision": "adopt",
                        "rationale": "The fixture issue describes a bounded heading change.",
                        "reasons": ["fixture acceptance details are actionable"],
                        "dependencies": [],
                        "estimate_minutes": 30,
                        "reconsideration": "Revisit if the issue snapshot changes.",
                    },
                    metadata,
                )
            return (
                {
                    "verdict": "PASS",
                    "decision": "adopt",
                    "rationale": "Independently checked the fixture issue and worker decision.",
                },
                metadata,
            )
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
                            "evidence_paths": [source_path],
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
                        "scope": f"The visible text in {source_path}.",
                    },
                },
                metadata,
            )
        if stage == "implement":
            return (
                {
                    "summary": "Update the checkout page heading.",
                    "edits": [{"path": source_path, "content": "<h1>Checkout review</h1>\n"}],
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

    def __init__(self, snapshot, recipe_value, *, run_id=None, ttl_seconds=None):
        self.snapshot = Path(snapshot)
        self.recipe = recipe_value
        self.run_id = run_id
        self.ttl_seconds = ttl_seconds
        self.health = {
            "status": "healthy",
            "image": recipe_value["image"],
            "image_id": _IMAGE_ID,
            "docker_context": "default",
            "http_status": 200,
        }
        self._proxy_thread = _DeadThread()
        self.proxy_stopped = False
        self.cleanup_status = {"status": "removed"}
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
        return self._run_checks(self.recipe["checks"])

    def run_regression_checks(self, check_ids):
        by_id = {item["id"]: item for item in self.recipe["checks"]}
        return self._run_checks([by_id[identifier] for identifier in check_ids])

    def _run_checks(self, checks):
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
            for item in checks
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
        self.snapshot_root_patch = patch(
            "factory.workflow._default_snapshot_root",
            return_value=self.root / "persistent-snapshots",
        )
        self.snapshot_root_patch.start()
        self.addCleanup(self.snapshot_root_patch.stop)
        self.auth_patch = patch(
            "factory.runtime_auth.default_key_path",
            return_value=self.root / "operator-config" / "runtime-auth.key",
        )
        self.auth_patch.start()
        self.addCleanup(self.auth_patch.stop)
        self.residue_patch = patch(
            "factory.workflow.preview.run_residue",
            return_value={"status": "absent", "active": 0, "expired": 0},
        )
        self.residue_patch.start()
        self.addCleanup(self.residue_patch.stop)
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

    def scoped_factory(self, *, paths=("README.md",)):
        scoped_recipe = recipe()
        scoped_recipe["image"] = _IMAGE_ID
        self.agent.scoped_source_path = paths[0]
        issue = workflow.sources.read_issue(
            self.repo, "example/project#7", self.fixture
        )
        grant_payload = {
            "schema_version": 1,
            "repo_root": str(self.repo.root),
            "git_common_dir": str(self.repo.state_dir.parent),
            "base_revision": self.repo.revision,
            "issue": "example/project#7",
            "issue_sha256": self_host.issue_digest(issue, self.repo.revision),
            "paths": list(paths),
            "runner_sha256": self_host.runner_sha256(),
            "recipe_sha256": self_host.recipe_digest(scoped_recipe),
            "image_id": _IMAGE_ID,
        }
        grant_path = self.root.resolve() / f"grant-{len(paths)}.json"
        grant_path.write_text(json.dumps(grant_payload), encoding="utf-8")
        grant_path.chmod(0o600)
        grant = self_host.load_grant(grant_path, self.repo)
        return Factory(self.repo, self.agent, scoped_recipe, self_host=grant), grant

    def run_before_issue(self, run_id):
        self.factory.run_stage(run_id, "analyze")
        self.factory.run_stage(run_id, "graph")

    def triage_bound_issue(self, factory, run_id):
        result = factory.triage_issue_intake(run_id)
        self.assertEqual(result["status"], "reviewed")
        self.assertEqual(result["decision"], "adopt")
        self.assertEqual(result["review_verdict"], "PASS")
        self.assertNotEqual(result["worker_session_id"], result["reviewer_session_id"])
        return result

    def run_through_implementation(self, run_id):
        self.run_before_issue(run_id)
        self.factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(self.factory, run_id)
        for stage in ("requirements", "spec", "implement"):
            self.factory.run_stage(run_id, stage)

    def run_through_preview(self, run_id):
        self.run_through_implementation(run_id)
        self.factory.run_stage(run_id, "preview")

    def _runtime_record(self, stage, role, *, outcome="completed"):
        return runtime_profile.make_call_record(
            stage=stage,
            role=role,
            requested_timeout_seconds=180,
            effective_timeout_seconds=180,
            elapsed_ms=25,
            outcome=outcome,
        )

    def test_runtime_records_are_persisted_per_attempt_without_retry_bleed(self):
        class TimeoutOnceAgents(FixtureAgents):
            failed_once = False

            def respond(inner_self, stage, role, instructions, data, schema):
                if stage == "requirements" and role == "worker" and not inner_self.failed_once:
                    inner_self.failed_once = True
                    error = AgentTimeoutError("bounded request timed out")
                    error.runtime_record = self._runtime_record(
                        stage, role, outcome="timed_out"
                    )
                    raise error
                response, metadata = super(TimeoutOnceAgents, inner_self).respond(
                    stage, role, instructions, data, schema
                )
                metadata["runtime_record"] = self._runtime_record(stage, role)
                return response, metadata

        agents = TimeoutOnceAgents()
        factory = Factory(self.repo, agents, recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        factory.run_stage(run_id, "requirements")
        history = factory.store.load(run_id)["stages"]["requirements"]["history"]
        self.assertEqual([entry["status"] for entry in history], ["failed", "passed"])
        self.assertEqual([item["observed"]["outcome"] for item in history[0]["runtime"]], ["timed_out"])
        self.assertEqual(
            [item["role"] for item in history[1]["runtime"]], ["worker", "reviewer"]
        )
        status = factory.status(run_id)
        self.assertEqual(status["stages"]["requirements"]["history"][0]["failure_class"], "model_timeout")
        self.assertEqual(len(status["stages"]["requirements"]["history"][1]["runtime"]), 2)

    def test_tampered_approved_preview_fails_keyed_auth_before_docker(self):
        run_id = self.factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            self.run_through_preview(run_id)
        state = self.factory.store.load(run_id)
        preview_record = state["stages"]["preview"]
        preview_artifact = preview_record["artifact"]
        preview_artifact["commit"] = "0" * 40
        digest = state_module._digest(preview_artifact)
        stable_digest = state_module._stable_artifact_digest(preview_artifact)
        preview_record["artifact_sha256"] = digest
        preview_record["history"][-1]["artifact_sha256"] = digest
        preview_record["history"][-1]["artifact_stable_sha256"] = stable_digest
        with closing(self.factory.store._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            self.factory.store._write_state(db, state)
            db.commit()
        self.factory.store.load(run_id)
        with patch("factory.workflow._PreviewStartupBoundary") as deployment:
            with self.assertRaisesRegex(StateError, "Preview authorization failed"):
                self.factory.run_stage(run_id, "verify")
        deployment.assert_not_called()

    def test_missing_external_recipe_or_auth_key_stops_before_docker(self):
        run_id = self.factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            self.run_through_preview(run_id)
        state = self.factory.store.load(run_id)
        no_recipe = Factory(self.repo, FixtureAgents(), None)
        with patch("factory.workflow._PreviewStartupBoundary") as deployment:
            with self.assertRaises(WorkflowError):
                no_recipe._verify(state)
        deployment.assert_not_called()

        missing_key = self.root / "missing-key-dir" / "runtime-auth.key"
        with patch("factory.runtime_auth.default_key_path", return_value=missing_key):
            with patch("factory.workflow._PreviewStartupBoundary") as deployment:
                with self.assertRaisesRegex(WorkflowError, "authorization key is missing"):
                    self.factory._verify(state)
            deployment.assert_not_called()

    def test_analyze_review_summary_reports_full_bounded_inventory_and_excerpt_omissions(self):
        analysis = analysis_artifact("a" * 40, omitted=4)
        summary = workflow._review_summary("analyze", analysis)
        self.assertEqual(summary["summary"]["tracked_entries"], 38)
        self.assertEqual(
            (summary["file_inventory"]["total"], summary["file_inventory"]["shown"],
             summary["file_inventory"]["omitted"], summary["file_inventory"]["truncated"]),
            (34, 34, 0, False),
        )
        self.assertEqual(len(summary["file_inventory"]["items"]), 34)
        self.assertEqual(
            (summary["file_details"]["total"], summary["file_details"]["shown"],
             summary["file_details"]["omitted"], summary["file_details"]["truncated"]),
            (34, 12, 22, True),
        )

    def test_graph_review_summary_closes_sample_edges_and_reaches_late_edges(self):
        nodes = [
            {
                "id": f"file:src/module_{index:02}.py",
                "kind": "file",
                "path": f"src/module_{index:02}.py",
                "blob": f"{index + 1:040x}",
                "size": 12,
            }
            for index in range(16)
        ]
        edges = []

        def edge(name, source, target):
            edges.append(
                {
                    "id": f"edge:{name}",
                    "kind": "imports",
                    "source": source,
                    "target": target,
                    "evidence": {
                        "revision": "a" * 40,
                        "path": source.removeprefix("file:"),
                        "line": 1,
                        "text": "private source text",
                        "provenance": {"classification": "INFERRED", "method": "python-import"},
                    },
                }
            )

        edge("first", nodes[0]["id"], nodes[15]["id"])
        for index in range(1, 11, 2):
            edge(f"pair-{index}", nodes[index]["id"], nodes[index + 1]["id"])
        for index in range(18):
            edge(f"skipped-{index}", nodes[11]["id"], nodes[12]["id"])
        edge("late", nodes[0]["id"], nodes[15]["id"])
        artifact = {
            "schema_version": workflow.sources.GRAPH_SCHEMA_VERSION,
            "revision": "a" * 40,
            "nodes": nodes,
            "edges": edges,
            "summary": {"node_count": len(nodes), "edge_count": len(edges), "omitted_edges": 0},
        }

        summary = workflow._review_summary("graph", artifact)
        self.assertEqual(summary["graph_schema_version"], workflow.sources.GRAPH_SCHEMA_VERSION)
        node_ids = {item["id"] for item in summary["nodes"]["items"]}
        self.assertIn("file:src/module_15.py", node_ids)
        self.assertIn("edge:late", {item["id"] for item in summary["edges"]["items"]})
        self.assertEqual(
            (summary["nodes"]["total"], summary["nodes"]["shown"], summary["nodes"]["omitted"]),
            (16, 12, 4),
        )
        self.assertEqual(
            (summary["edges"]["total"], summary["edges"]["shown"], summary["edges"]["omitted"]),
            (25, 7, 18),
        )
        for item in summary["edges"]["items"]:
            self.assertIn(item["source"], node_ids)
            self.assertIn(item["target"], node_ids)
            self.assertEqual(
                item["evidence"]["provenance"],
                {"classification": "INFERRED", "method": "python-import"},
            )
            self.assertNotIn("text", item["evidence"])
        self.assertNotIn("private source text", json.dumps(summary))

    def test_graph_review_validation_rejects_bad_counts_endpoints_and_evidence(self):
        analysis = analysis_artifact(
            self.repo.revision,
            paths=["pkg/first.py", "pkg/second.py"],
        )
        analysis["files"][0]["excerpt"] = "import pkg.second"
        analysis["files"][0]["size"] = len("import pkg.second")
        analysis["summary"]["included_text_bytes"] += len("import pkg.second") - len("source 0")
        analysis["summary"]["scanned_blob_bytes"] = analysis["summary"]["included_text_bytes"]
        graph = workflow.sources.build_graph(analysis)
        graph["producer"] = {"kind": "deterministic_source", "operation": "build_graph"}
        self.assertTrue(graph["edges"])
        workflow._validate_graph_review_artifact(graph, analysis, self.repo.revision)

        bad_count = json.loads(json.dumps(graph))
        bad_count["summary"]["edge_count"] += 1
        with self.assertRaisesRegex(WorkflowError, "counts"):
            workflow._validate_graph_review_artifact(bad_count, analysis, self.repo.revision)

        bad_revision = json.loads(json.dumps(graph))
        bad_revision["revision"] = "b" * 40
        with self.assertRaisesRegex(WorkflowError, "pinned revision"):
            workflow._validate_graph_review_artifact(bad_revision, analysis, self.repo.revision)

        bad_endpoint = json.loads(json.dumps(graph))
        bad_endpoint["edges"][0]["target"] = "file:pkg/missing.py"
        with self.assertRaisesRegex(WorkflowError, "endpoints or evidence"):
            workflow._validate_graph_review_artifact(bad_endpoint, analysis, self.repo.revision)

        bad_evidence = json.loads(json.dumps(graph))
        bad_evidence["edges"][0]["evidence"]["text"] = "changed evidence"
        with self.assertRaisesRegex(WorkflowError, "endpoints or evidence"):
            workflow._validate_graph_review_artifact(bad_evidence, analysis, self.repo.revision)

        bad_schema = json.loads(json.dumps(graph))
        bad_schema["schema_version"] = 1
        with self.assertRaisesRegex(WorkflowError, "pinned revision"):
            workflow._validate_graph_review_artifact(bad_schema, analysis, self.repo.revision)

        bad_provenance = json.loads(json.dumps(graph))
        bad_provenance["edges"][0]["evidence"]["provenance"]["classification"] = "EXTRACTED"
        with self.assertRaisesRegex(WorkflowError, "endpoints or evidence"):
            workflow._validate_graph_review_artifact(bad_provenance, analysis, self.repo.revision)

    def test_graph_export_requires_approved_chain_and_preserves_digest_approved_legacy_shape(self):
        (self.repo_root / "app.py").write_text("import lib\n", encoding="utf-8")
        (self.repo_root / "lib.py").write_text("VALUE = 1\n", encoding="utf-8")
        self.git("add", "app.py", "lib.py")
        self.git("commit", "-m", "add graph fixture")
        factory = Factory(Repository(self.repo_root), FixtureAgents(), recipe())

        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        graph = factory.export_graph(run_id)
        self.assertEqual(graph["schema_version"], workflow.sources.GRAPH_SCHEMA_VERSION)
        self.assertEqual(graph["revision"], factory.repo.revision)
        self.assertTrue(graph["edges"])

        legacy_state = factory.store.load(run_id)
        legacy_graph = legacy_state["stages"]["graph"]["artifact"]
        legacy_graph.pop("schema_version")
        legacy_graph.pop("symbol_graph")
        legacy_graph["summary"] = {
            key: legacy_graph["summary"][key]
            for key in ("node_count", "edge_count", "omitted_edges")
        }
        for edge in legacy_graph["edges"]:
            edge["evidence"].pop("provenance")
        legacy_digest = state_module._digest(legacy_graph)
        legacy_stable_digest = state_module._stable_artifact_digest(legacy_graph)
        graph_record = legacy_state["stages"]["graph"]
        graph_record["artifact_sha256"] = legacy_digest
        graph_record["history"][-1]["artifact_sha256"] = legacy_digest
        graph_record["history"][-1]["artifact_stable_sha256"] = legacy_stable_digest
        with closing(sqlite3.connect(factory.store.run_dir(run_id) / "state.sqlite3")) as db:
            with db:
                factory.store._write_state(db, legacy_state)

        legacy_graph = factory.export_graph(run_id)
        self.assertNotIn("schema_version", legacy_graph)
        self.assertTrue(
            all("provenance" not in edge["evidence"] for edge in legacy_graph["edges"])
        )

        bad_revision = dict(legacy_graph, revision="b" * 40)
        with patch.object(factory.store, "get_artifact", return_value=bad_revision):
            with self.assertRaisesRegex(WorkflowError, "pinned source revision"):
                factory.export_graph(run_id)

        tampered_state = factory.store.load(run_id)
        tampered_state["stages"]["graph"]["artifact"]["nodes"][0]["path"] = "../outside.py"
        with closing(sqlite3.connect(factory.store.run_dir(run_id) / "state.sqlite3")) as db:
            with db:
                factory.store._write_state(db, tampered_state)
        with self.assertRaisesRegex(StateError, "Artifact digest"):
            factory.export_graph(run_id)

    def test_malformed_analysis_counts_fail_closed_before_reviewer_call(self):
        malformed = analysis_artifact(self.repo.revision, paths=["index.html", "README.md"])
        malformed["summary"]["included_files"] = 1
        run_id = self.factory.new_run()
        with patch("factory.workflow.sources.analyze", return_value=malformed):
            with self.assertRaisesRegex(StateError, "file counts"):
                self.factory.run_stage(run_id, "analyze")
        self.assertEqual(self.agent.calls, [])
        self.assertEqual(self.factory.store.load(run_id)["stages"]["analyze"]["status"], "failed")

    def test_ordinary_consumers_read_full_saved_revision_after_head_and_worktree_change(self):
        original = (
            "Pinned source beginning\n"
            + "段落の本文と説明です。\n" * 900
            + "PINNED_SOURCE_TAIL_726c1d\n"
        )
        self.assertGreater(len(original.encode("utf-8")), 4_000)
        (self.repo_root / "README.md").write_text(original, encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-m", "pin long source fixture")

        pinned_repo = Repository(self.repo_root)
        pinned_revision = pinned_repo.revision
        initial_factory = Factory(pinned_repo, self.agent, recipe())
        run_id = initial_factory.new_run()
        initial_factory.run_stage(run_id, "analyze")
        initial_factory.run_stage(run_id, "graph")
        initial_factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(initial_factory, run_id)
        pinned_blob = self.git_text("rev-parse", f"{pinned_revision}:README.md")

        (self.repo_root / "README.md").write_text(
            "HEAD_ADVANCED_README_ONLY\n", encoding="utf-8"
        )
        self.git("add", "README.md")
        self.git("commit", "-m", "advance head after approved analysis")
        resumed_repo = Repository(self.repo_root)
        self.assertNotEqual(resumed_repo.revision, pinned_revision)
        (self.repo_root / "README.md").write_text(
            "WORKTREE_DIRTY_README_ONLY\n", encoding="utf-8"
        )
        resumed_factory = Factory(resumed_repo, self.agent, recipe())
        saved = resumed_factory.store.load(run_id)
        self.assertEqual(saved["revision"], pinned_revision)

        for stage in ("requirements", "spec", "implement"):
            resumed_factory.run_stage(run_id, stage)

        requirements_worker = next(
            call for call in self.agent.calls
            if call["stage"] == "requirements" and call["role"] == "worker"
        )
        requirements_reviewer = next(
            call for call in self.agent.calls
            if call["stage"] == "requirements" and call["role"] == "reviewer"
        )
        implementation_worker = next(
            call for call in self.agent.calls
            if call["stage"] == "implement" and call["role"] == "worker"
        )
        implementation_reviewer = next(
            call for call in self.agent.calls
            if call["stage"] == "implement" and call["role"] == "reviewer"
        )
        contexts = [
            requirements_worker["data"]["source_files"],
            requirements_reviewer["data"]["prerequisites"]["pinned_source_files"],
            implementation_worker["data"]["source_files"],
            implementation_reviewer["data"]["prerequisites"]["pinned_source_files"],
        ]
        self.assertTrue(all(context == contexts[0] for context in contexts[1:]))
        readme = next(item for item in contexts[0] if item["path"] == "README.md")
        self.assertEqual(readme["blob"], pinned_blob)
        self.assertEqual(readme["content"], original)
        self.assertEqual(readme["size"], len(original.encode("utf-8")))
        self.assertNotIn("excerpt", readme)
        for context in contexts:
            serialized = json.dumps(context, ensure_ascii=False)
            self.assertNotIn("HEAD_ADVANCED_README_ONLY", serialized)
            self.assertNotIn("WORKTREE_DIRTY_README_ONLY", serialized)
        for call in (
            requirements_worker,
            requirements_reviewer,
            implementation_worker,
            implementation_reviewer,
        ):
            self.assertIn("omission_reason", call["instructions"])
            self.assertIn("unseen", call["instructions"].casefold())

    def test_ordinary_context_byte_budget_omits_whole_files_and_fits_later_files(self):
        synthetic_root = self.root / "budget-repo"
        synthetic_root.mkdir()

        def git(*args):
            return subprocess.run(
                ["git", "-C", str(synthetic_root), *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            )

        git("init", "--initial-branch=main")
        git("config", "user.email", "factory-tests@example.invalid")
        git("config", "user.name", "Factory Tests")
        original_files = {
            "00-budget-large-a.md": "界" * 75_000 + "\nLARGE_A_TAIL\n",
            "01-budget-large-b.md": "界" * 75_000 + "\nLARGE_B_TAIL\n",
        }
        original_files.update(
            {
                f"{index:02}-budget-small-{index}.md": "小さな資料の本文です。\n" * 80
                for index in range(2, 8)
            }
        )
        for path, content in original_files.items():
            (synthetic_root / path).write_text(content, encoding="utf-8")
        git("add", "--", *original_files)
        git("commit", "-m", "add context budget fixtures")

        repo = Repository(synthetic_root)
        analysis = workflow.sources.analyze(repo, repo.revision)
        context = workflow._source_context(
            repo,
            repo.revision,
            analysis,
            {"title": "Review budget documents"},
        )
        self.assertEqual([item["path"] for item in context], sorted(original_files))
        self.assertLessEqual(
            len(workflow._json_text(context).encode("utf-8")),
            workflow.MAX_SOURCE_CONTEXT_JSON_BYTES,
        )
        self.assertEqual(context[0]["content"], original_files[context[0]["path"]])
        omitted = context[1]
        self.assertIsNone(omitted["content"])
        self.assertEqual(
            omitted["omission_reason"], "serialized_source_context_byte_limit"
        )
        self.assertNotIn("excerpt", omitted)
        self.assertNotIn("界", json.dumps(omitted, ensure_ascii=False))
        for item in context[2:]:
            self.assertEqual(item["content"], original_files[item["path"]])
            self.assertNotIn("omission_reason", item)

    def test_scoped_model_payloads_omit_out_of_scope_source_text(self):
        marker = "OUTSIDE_SCOPE_SENTINEL_7e42a91f"
        (self.repo_root / "index.html").write_text(
            marker + "\n<h1>Checkout</h1>\n", encoding="utf-8"
        )
        self.git("add", "index.html")
        self.git("commit", "-m", "add distinct out-of-scope source marker")
        self.repo = Repository(self.repo_root)
        factory, _grant = self.scoped_factory(paths=("README.md",))
        run_id = factory.new_run()

        with patch("factory.workflow.tempfile.gettempdir", return_value=str(self.root)):
            factory.run_stage(run_id, "analyze")
            factory.run_stage(run_id, "graph")
            factory.bind_issue(run_id, "example/project#7", self.fixture)
            self.triage_bound_issue(factory, run_id)
            for stage in ("requirements", "spec", "implement", "preview", "verify", "report"):
                factory.run_stage(run_id, stage)

        for call in self.agent.calls:
            with self.subTest(stage=call["stage"], role=call["role"]):
                self.assertNotIn(marker, json.dumps(call, ensure_ascii=False))

        analyze_review = next(
            call for call in self.agent.calls
            if call["stage"] == "analyze" and call["role"] == "reviewer"
        )
        self.assertIn(
            "README.md",
            json.dumps(analyze_review["data"]["artifact"]["file_inventory"]),
        )
        self.assertEqual(
            [item["path"] for item in analyze_review["data"]["artifact"]["file_details"]["items"]],
            ["README.md"],
        )

        graph_review = next(
            call for call in self.agent.calls
            if call["stage"] == "graph" and call["role"] == "reviewer"
        )
        approved_analysis = graph_review["data"]["prerequisites"]["approved_analysis"]
        self.assertEqual(
            [item["path"] for item in approved_analysis["file_details"]["items"]],
            ["README.md"],
        )

        requirements_worker = next(
            call for call in self.agent.calls
            if call["stage"] == "requirements" and call["role"] == "worker"
        )
        requirements_review = next(
            call for call in self.agent.calls
            if call["stage"] == "requirements" and call["role"] == "reviewer"
        )
        worker_context = requirements_worker["data"]["source_files"]
        reviewer_context = requirements_review["data"]["prerequisites"]["pinned_source_files"]
        self.assertEqual(worker_context, reviewer_context)
        self.assertEqual([item["path"] for item in worker_context], ["README.md"])
        self.assertEqual(worker_context[0]["content"], "A checkout page fixture for the workflow.\n")

    def test_scoped_requirements_support_approved_new_file_evidence(self):
        factory, _grant = self.scoped_factory(
            paths=("README.md", "docs/self-hosting.md")
        )
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)

        original_respond = self.agent.respond

        def cite_approved_new_path(stage, role, instructions, data, schema):
            response, metadata = original_respond(stage, role, instructions, data, schema)
            if stage == "requirements" and role == "worker":
                response["requirements"][0]["evidence_paths"] = ["docs/self-hosting.md"]
            return response, metadata

        with patch.object(self.agent, "respond", side_effect=cite_approved_new_path):
            result = factory.run_stage(run_id, "requirements")

        self.assertEqual(
            result["requirements"][0]["evidence_paths"], ["docs/self-hosting.md"]
        )
        worker = next(
            call for call in self.agent.calls
            if call["stage"] == "requirements" and call["role"] == "worker"
        )
        reviewer = next(
            call for call in self.agent.calls
            if call["stage"] == "requirements" and call["role"] == "reviewer"
        )
        worker_context = worker["data"]["source_files"]
        reviewer_context = reviewer["data"]["prerequisites"]["pinned_source_files"]
        self.assertEqual(worker_context, reviewer_context)
        self.assertEqual(
            worker_context,
            [
                {
                    "path": "README.md",
                    "blob": self.git_text("rev-parse", "HEAD:README.md"),
                    "content": "A checkout page fixture for the workflow.\n",
                },
                {"path": "docs/self-hosting.md", "blob": None, "content": None},
            ],
        )

    def test_scoped_run_uses_one_exact_full_context_and_returns_read_only_receipt(self):
        factory, grant = self.scoped_factory()
        run_id = factory.new_run()
        created = factory.store.load(run_id)
        self.assertEqual(created["schema_version"], 2)
        self.assertEqual(created["self_host_scope"], grant.record())

        with (
            patch("factory.workflow.tempfile.gettempdir", return_value=str(self.root)),
            patch.object(
                workflow.branch,
                "scoped_source_context",
                wraps=workflow.branch.scoped_source_context,
            ) as scoped_context,
        ):
            factory.run_stage(run_id, "analyze")
            factory.run_stage(run_id, "graph")
            factory.bind_issue(run_id, "example/project#7", self.fixture)
            self.triage_bound_issue(factory, run_id)
            for stage in ("requirements", "spec", "implement", "preview", "verify"):
                factory.run_stage(run_id, stage)
            self.assertEqual(scoped_context.call_count, 1)

            implementation_worker = next(
                call
                for call in self.agent.calls
                if call["stage"] == "implement" and call["role"] == "worker"
            )
            implementation_review = next(
                call
                for call in self.agent.calls
                if call["stage"] == "implement" and call["role"] == "reviewer"
            )
            worker_context = implementation_worker["data"]["source_files"]
            reviewer_context = implementation_review["data"]["prerequisites"]["pinned_source_files"]
            self.assertEqual(worker_context, reviewer_context)
            self.assertEqual([item["path"] for item in worker_context], ["README.md"])
            self.assertEqual(
                worker_context[0]["content"],
                "A checkout page fixture for the workflow.\n",
            )
            self.assertRegex(worker_context[0]["blob"], r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
            self.assertNotIn("index.html", json.dumps(worker_context))
            self.assertNotIn("grant_path", json.dumps(implementation_worker["data"]))
            self.assertNotIn("argv", json.dumps(implementation_worker["data"]))
            scope_digest = workflow._canonical_digest(["README.md"])
            self.assertEqual(implementation_worker["data"]["scope_sha256"], scope_digest)
            self.assertEqual(
                implementation_review["data"]["prerequisites"]["scope_sha256"],
                scope_digest,
            )

            state = factory.store.load(run_id)
            for stage in ("implement", "preview", "verify"):
                self.assertEqual(state["stages"][stage]["status"], "passed")
            preview_artifact = state["stages"]["preview"]["artifact"]
            state_bytes_before = (factory.store.run_dir(run_id) / "state.sqlite3").read_bytes()
            refs_before = self.git_text("for-each-ref", "--format=%(refname):%(objectname)", "refs/heads/factory/")
            deployments_before = len(FakeDeployment.instances)
            receipt = factory.self_host_receipt(run_id)
            self.assertEqual(receipt["base_revision"], self.repo.revision)
            self.assertEqual(receipt["commit"], preview_artifact["commit"])
            self.assertEqual(receipt["tree"], preview_artifact["tree"])
            self.assertEqual(receipt["delta_sha256"], preview_artifact["scoped_delta_sha256"])
            self.assertEqual(receipt["image_id"], _IMAGE_ID)
            self.assertTrue(receipt["verify_checks"])
            self.assertTrue(all(item["passed"] for item in receipt["verify_checks"]))
            self.assertNotIn("README.md", json.dumps(receipt))
            self.assertNotIn("snapshot_path", receipt)
            self.assertEqual((factory.store.run_dir(run_id) / "state.sqlite3").read_bytes(), state_bytes_before)
            self.assertEqual(
                self.git_text("for-each-ref", "--format=%(refname):%(objectname)", "refs/heads/factory/"),
                refs_before,
            )
            self.assertEqual(len(FakeDeployment.instances), deployments_before)

            served = factory.serve(run_id)
            self.assertTrue(served["active_while_command_ran"])

    def test_scoped_issue_and_stale_grant_fail_before_binding_or_cached_pass(self):
        factory, grant = self.scoped_factory()
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        attempts_before = factory.store.load(run_id)["stages"]["analyze"]["attempts"]
        stale_grant = replace(grant, runner_sha256="0" * 64)
        factory._self_host_grant = stale_grant
        with self.assertRaisesRegex(WorkflowError, "Self-host grant or runtime"):
            factory.run_stage(run_id, "analyze")
        self.assertEqual(factory.store.load(run_id)["stages"]["analyze"]["attempts"], attempts_before)

        factory._self_host_grant = grant
        factory.run_stage(run_id, "graph")
        self.write_issue(body="The approved body changed after the grant was pinned.")
        with self.assertRaisesRegex(WorkflowError, "Issue content"):
            factory.bind_issue(run_id, "example/project#7", self.fixture)
        state = factory.store.load(run_id)
        self.assertIsNone(state["issue"])

    def test_scoped_implementation_rejects_unlisted_path_before_branch_creation(self):
        factory, _grant = self.scoped_factory()
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        self.triage_bound_issue(factory, run_id)
        factory.run_stage(run_id, "requirements")
        factory.run_stage(run_id, "spec")
        original_respond = self.agent.respond

        def out_of_scope(stage, role, instructions, data, schema):
            response, metadata = original_respond(stage, role, instructions, data, schema)
            if stage == "implement" and role == "worker":
                response["edits"][0]["path"] = "index.html"
            return response, metadata

        with patch.object(self.agent, "respond", side_effect=out_of_scope):
            with patch.object(workflow.branch, "create_review_branch") as create_branch:
                with self.assertRaisesRegex(StateError, "Stage implement failed"):
                    factory.run_stage(run_id, "implement")
                create_branch.assert_not_called()
        self.assertEqual(factory.store.load(run_id)["stages"]["implement"]["status"], "failed")

    def test_full_reviewed_run_saves_safe_report_and_serves_verified_snapshot(self):
        run_id = self.factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            self.factory.run_stage(run_id, "analyze")
            self.factory.run_stage(run_id, "graph")

            with self.assertRaisesRegex(StateError, "issue"):
                self.factory.run_stage(run_id, "requirements")
            self.factory.bind_issue(run_id, "example/project#7", self.fixture)
            self.triage_bound_issue(self.factory, run_id)
            for stage in STAGES[2:]:
                self.factory.run_stage(run_id, stage)

            state = self.factory.store.load(run_id)
            self.assertEqual(
                {stage: state["stages"][stage]["status"] for stage in STAGES},
                {stage: "passed" for stage in STAGES},
            )
            normalized_recipe_digest = workflow._canonical_digest(
                workflow.preview.normalize_recipe(self.factory.recipe)
            )
            spec_artifact = state["stages"]["spec"]["artifact"]
            preview_artifact = state["stages"]["preview"]["artifact"]
            verify_artifact = state["stages"]["verify"]["artifact"]
            acceptance_plan_sha256 = spec_artifact["acceptance_plan_sha256"]
            self.assertEqual(spec_artifact["recipe_digest"], normalized_recipe_digest)
            self.assertEqual(preview_artifact["acceptance_plan_sha256"], acceptance_plan_sha256)
            self.assertEqual(verify_artifact["acceptance_plan_sha256"], acceptance_plan_sha256)
            self.assertIn(
                "acceptance_plan_binding",
                [item["id"] for item in state["checks"]["verify"]],
            )
            self.assertTrue(
                next(
                    item
                    for item in state["checks"]["verify"]
                    if item["id"] == "acceptance_plan_binding"
                )["passed"]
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
            analysis_artifact = state["stages"]["analyze"]["artifact"]
            requirements_worker = next(
                call for call in self.agent.calls
                if call["stage"] == "requirements" and call["role"] == "worker"
            )
            expected_source_context = requirements_worker["data"]["source_files"]
            self.assertEqual(
                req_review["data"]["prerequisites"]["pinned_source_files"],
                expected_source_context,
            )
            for item in expected_source_context:
                source = self.git("cat-file", "blob", item["blob"]).stdout.decode(
                    "utf-8", "strict"
                )
                self.assertEqual(item["content"], source)
                self.assertEqual(item["size"], len(source.encode("utf-8")))
                self.assertEqual(
                    item["blob"],
                    self.git_text("rev-parse", f"{state['revision']}:{item['path']}"),
                )
                self.assertNotIn("excerpt", item)
            analyze_review = next(
                call for call in self.agent.calls
                if call["stage"] == "analyze" and call["role"] == "reviewer"
            )
            self.assertEqual(
                analyze_review["data"]["prerequisites"]["pinned_source_files"],
                expected_source_context,
            )
            graph_review = next(
                call for call in self.agent.calls
                if call["stage"] == "graph" and call["role"] == "reviewer"
            )
            self.assertEqual(
                graph_review["data"]["prerequisites"]["approved_analysis"],
                workflow._review_summary("analyze", analysis_artifact),
            )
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
            status_mapping = self.factory.status(run_id)["acceptance_mapping"]
            self.assertEqual(status_mapping["plan_sha256"], acceptance_plan_sha256)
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

    def test_worker_retry_preserves_block_feedback_across_failure_and_changed_artifact(self):
        class FeedbackRetryAgents(FixtureAgents):
            failed_after_block = False
            feedback_payloads = []

            def respond(inner_self, stage, role, instructions, data, schema):
                feedback = data.get("prior_attempt_feedback") if isinstance(data, dict) else None
                if stage == "requirements" and role == "worker" and feedback:
                    inner_self.feedback_payloads.append(feedback)
                    if not inner_self.failed_after_block:
                        inner_self.failed_after_block = True
                        raise AgentResponseContractError("fixture failure after BLOCK feedback")
                    response, metadata = super(FeedbackRetryAgents, inner_self).respond(
                        stage, role, instructions, data, schema
                    )
                    response["requirements"][0]["text"] += " New independent evidence was applied."
                    return response, metadata
                return super(FeedbackRetryAgents, inner_self).respond(
                    stage, role, instructions, data, schema
                )

        agent = FeedbackRetryAgents(block_once={"requirements"})
        factory = Factory(self.repo, agent, recipe())
        run_id = factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            factory.run_stage(run_id, "analyze")
            factory.run_stage(run_id, "graph")
            factory.bind_issue(run_id, "example/project#7", self.fixture)
            with self.assertRaisesRegex(StateError, "blocked by review"):
                factory.run_stage(run_id, "requirements")
            with self.assertRaisesRegex(StateError, "Stage requirements failed"):
                factory.run_stage(
                    run_id,
                    "requirements",
                    retry_reason="review_feedback_applied",
                )
            result = factory.run_stage(
                run_id,
                "requirements",
                retry_reason="review_feedback_applied",
            )
        self.assertEqual(result["requirements"][0]["id"], "REQ-001")
        worker_calls = [
            call for call in agent.calls
            if call["stage"] == "requirements" and call["role"] == "worker"
        ]
        self.assertIsNone(worker_calls[0]["data"]["prior_attempt_feedback"])
        expected_feedback = {
                "attempt": 1,
                "reason_code": "requirement_mismatch",
                "feedback_ids": ["REQ-001"],
                "failed_check_ids": [],
                "feedback_status": "identified",
                "feedback_evidence": [
                    {"id": "REQ-001", "provenance": "candidate_requirement"}
                ],
                "review_sha256": factory.store.load(run_id)["stages"]["requirements"]["history"][0]["review_sha256"],
        }
        self.assertEqual(worker_calls[1]["data"]["prior_attempt_feedback"], expected_feedback)
        self.assertEqual(agent.feedback_payloads, [expected_feedback, expected_feedback])
        state = factory.store.load(run_id)
        self.assertEqual(state["stages"]["requirements"]["attempts"], 3)
        self.assertEqual(
            [entry["status"] for entry in state["stages"]["requirements"]["history"]],
            ["blocked", "failed", "passed"],
        )
        self.assertEqual(
            state["stages"]["requirements"]["history"][1]["prior_block"]["feedback_ids"],
            ["REQ-001"],
        )
        self.assertEqual(state["reviews"]["requirements"]["reason_code"], "none")

    def test_stage_gates_wrong_branch_sha_and_snapshot_orphan_retry(self):
        run_id = self.factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            self.run_before_issue(run_id)
            self.factory.bind_issue(run_id, "example/project#7", self.fixture)
            self.triage_bound_issue(self.factory, run_id)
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

    def _assert_preview_export_failure_residue(
        self, *, preserve_candidate_ref: bool, expected_residue: str
    ):
        run_id = self.factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            self.run_through_implementation(run_id)
            FakeDeployment.instances = []
            ref_cleanup = (
                patch.object(self.factory, "_delete_candidate_ref")
                if preserve_candidate_ref
                else contextlib.nullcontext()
            )
            with ref_cleanup:
                with patch.object(
                    workflow.branch,
                    "export_snapshot",
                    side_effect=workflow.branch.BranchError("synthetic fixture export failure"),
                ):
                    with self.assertRaisesRegex(StateError, "Stage preview failed"):
                        self.factory.run_stage(run_id, "preview")

        state_before_status = self.factory.store.load(run_id)
        self.assertEqual(state_before_status["stages"]["preview"]["status"], "failed")
        self.assertNotIn("artifact", state_before_status["stages"]["preview"])
        self.assertEqual(FakeDeployment.instances, [])

        real_status = self.factory.status(run_id)
        self.assertEqual(real_status["branch_residue"]["status"], expected_residue)
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(
                ["status", "--repo", str(self.repo_root), "--run", run_id],
                factory_factory=lambda *_args: self.factory,
            )
        self.assertEqual(code, 0, stderr.getvalue())
        safe_status = json.loads(stdout.getvalue())["status"]
        self.assertEqual(safe_status["branch_residue"]["status"], expected_residue)
        self.assertEqual(safe_status["stages"]["preview"]["status"], "failed")
        self.assertIsNone(safe_status["preview"])
        self.assertIsNone(safe_status["branch"])
        self.assertEqual(safe_status["preview_trust"]["external_recipe"], "not_approved")
        self.assertEqual(safe_status["preview_trust"]["authorization"], "not_approved")
        self.assertEqual(self.factory.store.load(run_id), state_before_status)

    def test_preview_export_failure_reports_unadopted_branch_without_approval(self):
        self._assert_preview_export_failure_residue(
            preserve_candidate_ref=True,
            expected_residue="unadopted_candidate",
        )

    def test_preview_export_failure_reports_cleaned_absence_without_approval(self):
        self._assert_preview_export_failure_residue(
            preserve_candidate_ref=False,
            expected_residue="absent",
        )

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
                self.factory.run_stage(
                    run_id, "verify", retry_reason="environment_recovered"
                )
            state = self.factory.store.load(run_id)
            self.assertEqual(state["stages"]["verify"]["status"], "passed")
            self.assertEqual(
                self.git_text("for-each-ref", "--format=%(refname)", f"refs/heads/factory/{run_id}"),
                f"refs/heads/factory/{run_id}",
            )

    def test_blocked_preview_review_removes_its_candidate_and_rejects_exact_replay(self):
        agent = FixtureAgents(block_once={"preview"})
        factory = Factory(self.repo, agent, recipe())
        run_id = factory.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            factory.run_stage(run_id, "analyze")
            factory.run_stage(run_id, "graph")
            factory.bind_issue(run_id, "example/project#7", self.fixture)
            self.triage_bound_issue(factory, run_id)
            for stage in ("requirements", "spec", "implement"):
                factory.run_stage(run_id, stage)
            parent = factory._snapshot_parent(run_id)
            FakeDeployment.instances = []
            with patch("factory.workflow.preview.deployment", FakeDeployment):
                with self.assertRaisesRegex(StateError, "blocked by review"):
                    factory.run_stage(run_id, "preview")
                self.assertFalse(list(parent.glob("snapshot-*")))
                with self.assertRaisesRegex(StateError, "same stage artifact was already blocked"):
                    factory.run_stage(run_id, "preview")
        self.assertFalse(list(parent.glob("snapshot-*")))
        state = factory.store.load(run_id)
        self.assertEqual(
            [item["status"] for item in state["stages"]["preview"]["history"]],
            ["blocked", "failed"],
        )
        self.assertEqual(
            self.git_text("for-each-ref", "--format=%(refname)", f"refs/heads/factory/{run_id}"),
            "",
        )

    def test_missing_recipe_category_stops_before_branch_or_deploy(self):
        incomplete = Factory(self.repo, FixtureAgents(), recipe(include_red_team=False))
        run_id = incomplete.new_run()
        with patch("factory.workflow.tempfile.gettempdir", return_value=self.temporary.name):
            incomplete.run_stage(run_id, "analyze")
            incomplete.run_stage(run_id, "graph")
            incomplete.bind_issue(run_id, "example/project#7", self.fixture)
            self.triage_bound_issue(incomplete, run_id)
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
