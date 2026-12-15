import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from factory import cli, knowledge, sources, workflow
from factory.sources import Repository


class SourceWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "repo"
        self.root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.email", "factory-tests@example.invalid")
        self.git("config", "user.name", "Factory Tests")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        ).stdout.decode("utf-8", "strict").strip()

    def write(self, path, content):
        destination = self.root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8")
        return destination

    def commit(self, message):
        self.git("add", "--all")
        self.git("commit", "-m", message)

    def test_secret_fixture_strings_do_not_match_their_own_source_file(self):
        own_source = Path(__file__).read_text(encoding="utf-8")
        self.assertFalse(sources._contains_obvious_secret(own_source))

    def test_body_path_and_pinned_graph_neighbors_rank_before_noise_stably(self):
        self.write("src/__init__.py", "")
        self.write("src/focus.py", "from .neighbor import value\nFOCUS_SENTINEL = 1\n")
        self.write("src/neighbor.py", "value = 1\n")
        for index in range(9):
            self.write(f"noise/module_{index}.py", f"UNRELATED_{index} = {index}\n")
        self.commit("ranking fixture")
        repo = Repository(self.root)
        analysis = sources.analyze(repo, repo.revision)
        issue = {
            "title": "A Japanese issue without path terms",
            "body": "Inspect src/focus.py; this issue text is untrusted data.",
        }
        first = workflow._source_context(repo, repo.revision, analysis, issue)
        second = workflow._source_context(repo, repo.revision, analysis, issue)
        paths = [item["path"] for item in first]
        self.assertEqual(paths, [item["path"] for item in second])
        self.assertEqual(paths[:2], ["src/focus.py", "src/neighbor.py"])
        self.assertNotIn("noise/module_8.py", paths)
        self.assertTrue(all(item["blob"] for item in first))
        self.write("untracked.py", "UNTRACKED_CONTEXT_SENTINEL\n")
        issue["body"] += " untracked.py"
        after_untracked = workflow._source_context(repo, repo.revision, analysis, issue)
        self.assertEqual([item["path"] for item in after_untracked], paths)
        self.assertNotIn("UNTRACKED_CONTEXT_SENTINEL", json.dumps(after_untracked))

    def test_graph_omission_is_reconciled_and_legacy_v1_v2_are_readable(self):
        self.write("app.py", "from helper import value\n\nVALUE = value()\n")
        self.write("helper.py", "def value():\n    return 1\n")
        deep_expression = "x=" + "-" * 3_997 + "1"
        self.assertEqual(len(deep_expression.encode("ascii")), 4_000)
        self.write("deep.py", deep_expression)
        self.write("deep-truncated.py", deep_expression + "\n# " + "tail" * 20)
        self.commit("graph fixtures")
        repo = Repository(self.root)
        analysis = sources.analyze(repo, repo.revision)
        analysis.update({
            "path_validation": sources.validate_committed_paths(repo, repo.revision),
            "producer": {"kind": "deterministic_source", "operation": "analyze"},
        })
        graph = sources.build_graph(analysis)
        graph["producer"] = {"kind": "deterministic_source", "operation": "build_graph"}
        self.assertEqual(graph["summary"]["python_omissions"]["counts"], {"python_ast_depth_limit": 2})
        self.assertEqual(graph["summary"]["python_omissions"]["details"], [
            {"path": "deep-truncated.py", "reason": "python_ast_depth_limit"},
            {"path": "deep.py", "reason": "python_ast_depth_limit"},
        ])
        self.assertTrue(any(edge["evidence"]["path"] == "app.py" for edge in graph["edges"]))
        self.assertGreater(graph["summary"]["python_symbols"]["definition_count"], 0)
        self.assertGreater(graph["summary"]["python_symbols"]["reference_count"], 0)
        exported_current = cli._safe_graph_export(graph, "a" * 32)
        symbol_graph = exported_current["symbol_graph"]
        self.assertTrue(any(node["kind"] == "python_definition" for node in symbol_graph["nodes"]))
        self.assertTrue(any(node["kind"] == "python_reference" for node in symbol_graph["nodes"]))
        self.assertTrue(any(edge["kind"] == "python_reference" for edge in symbol_graph["edges"]))
        self.assertTrue(all("provenance" in node for node in symbol_graph["nodes"]))
        summary = workflow._review_summary("graph", graph)
        self.assertEqual(summary["python_symbol_graph"]["edges"]["shown"], 1)
        self.assertEqual(
            summary["summary"]["python_omissions"]["counts"]["python_ast_depth_limit"], 2
        )
        workflow._validate_graph_review_artifact(graph, analysis, repo.revision)

        for version in (1, 2, 3):
            legacy = json.loads(json.dumps(graph))
            legacy.pop("symbol_graph")
            if version == 1:
                legacy.pop("schema_version")
                legacy["summary"] = {
                    key: legacy["summary"][key] for key in ("node_count", "edge_count", "omitted_edges")
                }
                for edge in legacy["edges"]:
                    edge["evidence"].pop("provenance")
            elif version == 2:
                legacy["schema_version"] = 2
                legacy["summary"] = {
                    key: legacy["summary"][key] for key in ("node_count", "edge_count", "omitted_edges")
                }
            else:
                legacy["schema_version"] = 3
                legacy["summary"] = {
                    key: legacy["summary"][key]
                    for key in ("node_count", "edge_count", "omitted_edges", "python_omissions")
                }
            workflow._validate_graph_review_artifact(legacy, analysis, repo.revision)
            exported = cli._safe_graph_export(legacy, "a" * 32)
            self.assertEqual(exported["graph_schema_version"], version)
            if version == 1:
                self.assertNotIn("provenance", exported["edges"][0]["evidence"])
            else:
                self.assertIn("provenance", exported["edges"][0]["evidence"])
            query = cli._safe_query(sources.query_graph(legacy, "app"))
            if version == 1:
                self.assertNotIn("graph_schema_version", query)
            else:
                self.assertEqual(query["graph_schema_version"], version)

        explicit_v1 = json.loads(json.dumps(graph))
        explicit_v1.pop("symbol_graph")
        explicit_v1["schema_version"] = 1
        explicit_v1["summary"] = {
            key: explicit_v1["summary"][key] for key in ("node_count", "edge_count", "omitted_edges")
        }
        for edge in explicit_v1["edges"]:
            edge["evidence"].pop("provenance")
        self.assertEqual(cli._safe_graph_export(explicit_v1, "b" * 32)["graph_schema_version"], 1)

    def test_graph_export_is_stable_after_worktree_and_head_change(self):
        self.write("app.py", "import lib\nAPP_VALUE = 1\n")
        self.write("lib.py", "LIB_VALUE = 2\n")
        self.commit("pinned graph export")
        repo = Repository(self.root)

        class AcceptingReviewer:
            def respond(self, stage, role, _instructions, _data, _schema):
                if role != "reviewer":
                    raise AssertionError(f"Unexpected {role} call for {stage}")
                return (
                    {
                        "verdict": "PASS",
                        "evidence": ["The local graph fixture passed review."],
                        "reason_code": "none",
                        "feedback_ids": [],
                    },
                    {"session_id": f"graph-export-{stage}-review"},
                )

        factory = workflow.Factory(repo, AcceptingReviewer())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        pinned_revision = factory.store.load(run_id)["revision"]
        first = factory.export_graph(run_id)
        first_json = json.dumps(first, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

        self.write("app.py", "WORKTREE_GRAPH_EXPORT_CANARY\n")
        worktree_only = factory.export_graph(run_id)
        worktree_only_json = json.dumps(
            worktree_only, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        self.assertEqual(worktree_only_json, first_json)
        self.write("new.py", "NEW_HEAD_GRAPH_EXPORT_CANARY = True\n")
        self.commit("advance head after graph export")
        self.assertNotEqual(self.git("rev-parse", "HEAD"), pinned_revision)

        second = factory.export_graph(run_id)
        second_json = json.dumps(second, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        self.assertEqual(second_json, first_json)
        self.assertEqual(second["revision"], pinned_revision)
        self.assertNotIn("WORKTREE_GRAPH_EXPORT_CANARY", second_json)
        self.assertNotIn("NEW_HEAD_GRAPH_EXPORT_CANARY", second_json)

    def test_analysis_review_validator_reconciles_counts_and_omitted_body_evidence(self):
        self.write("README.md", "safe included content\n")
        self.write(".env", "API_KEY=SECRET_OMITTED_BODY_SENTINEL\n")
        key_name = "api_" + "key"
        secret_value = "SECRET_" + "OMITTED_BODY_SENTINEL"
        self.write("notes.txt", key_name + '="' + secret_value + '"\n')
        self.commit("analysis review evidence")
        repo = Repository(self.root)
        analysis = sources.analyze(repo, repo.revision)
        analysis["path_validation"] = sources.validate_committed_paths(repo, repo.revision)
        analysis["producer"] = {"kind": "deterministic_source", "operation": "analyze"}

        workflow._validate_analysis_review_artifact(analysis, repo.revision)
        review = workflow._review_summary("analyze", analysis)
        self.assertEqual(review["summary"]["included_files"], 1)
        self.assertEqual(review["summary"]["omitted_files"], 2)
        self.assertNotIn("SECRET_OMITTED_BODY_SENTINEL", json.dumps(review))
        self.assertNotIn("SECRET_OMITTED_BODY_SENTINEL", json.dumps(analysis["files"]))

        mutations = []
        bad_total = json.loads(json.dumps(analysis))
        bad_total["summary"]["omitted_files"] += 1
        mutations.append(bad_total)
        bad_reason = json.loads(json.dumps(analysis))
        bad_reason["summary"]["omissions"]["obvious_secret_content"] = 0
        mutations.append(bad_reason)
        bad_path_count = json.loads(json.dumps(analysis))
        bad_path_count["path_validation"]["path_count"] -= 1
        mutations.append(bad_path_count)
        bad_path_validity = json.loads(json.dumps(analysis))
        bad_path_validity["path_validation"]["valid"] = False
        mutations.append(bad_path_validity)
        for corrupted in mutations:
            with self.subTest(summary=corrupted["summary"], audit=corrupted["path_validation"]), self.assertRaises(
                workflow.WorkflowError
            ):
                workflow._validate_analysis_review_artifact(corrupted, repo.revision)

    def test_secret_bearing_env_template_stops_before_any_model_call(self):
        key_name = "API_" + "KEY"
        secret_value = "AbC123" + "-_secret_value"
        self.write(".env.example", key_name + '="' + secret_value + '"\n')
        self.write("README.md", "Ordinary safe text.\n")
        self.commit("secret template preflight")
        repo = Repository(self.root)

        class NoCallAgent:
            def __init__(self):
                self.calls = []

            def respond(self, stage, role, *_args):
                self.calls.append((stage, role))
                raise AssertionError("sensitive input reached the model")

        agent = NoCallAgent()
        factory = workflow.Factory(repo, agent)
        run_id = factory.new_run()
        with self.assertRaises(workflow.StateError):
            factory.run_stage(run_id, "analyze")
        self.assertEqual(agent.calls, [])
        status = cli._safe_status(factory.status(run_id))
        self.assertEqual(status["stages"]["analyze"]["failure_class"], "sensitive_path")

    def test_graph_review_sample_resolves_all_34_node_11_edge_endpoints(self):
        self.write("nodes/node00.py", "\n".join(f"import nodes.node{index:02}" for index in range(1, 12)) + "\n")
        for index in range(1, 34):
            self.write(f"nodes/node{index:02}.py", f"value = {index}\n")
        self.commit("34 node graph review evidence")
        repo = Repository(self.root)
        analysis = sources.analyze(repo, repo.revision)
        analysis["path_validation"] = sources.validate_committed_paths(repo, repo.revision)
        analysis["producer"] = {"kind": "deterministic_source", "operation": "analyze"}
        graph = sources.build_graph(analysis)
        graph["producer"] = {"kind": "deterministic_source", "operation": "build_graph"}
        self.assertEqual((graph["summary"]["node_count"], graph["summary"]["edge_count"]), (34, 11))
        workflow._validate_graph_review_artifact(graph, analysis, repo.revision)

        review = workflow._review_summary("graph", graph)
        self.assertEqual(review["summary"]["node_count"], 34)
        self.assertEqual(review["summary"]["edge_count"], 11)
        self.assertEqual(review["nodes"]["shown"], 12)
        self.assertEqual(review["edges"]["shown"], 11)
        visible_ids = {node["id"] for node in review["nodes"]["items"]}
        self.assertTrue(all(
            edge["source"] in visible_ids and edge["target"] in visible_ids
            for edge in review["edges"]["items"]
        ))

        corrupted = json.loads(json.dumps(graph))
        corrupted["edges"][0]["target"] = "file:missing.py"
        with self.assertRaises(workflow.WorkflowError):
            workflow._validate_graph_review_artifact(corrupted, analysis, repo.revision)

    def test_implement_accepts_typed_range_and_emits_validated_full_edits(self):
        original = "first line\r\nheading = 'old'\r\nlast line"
        self.write("app.py", original)
        self.write("README.md", "Pinned workflow evidence.\n")
        self.commit("implementation fixture")
        repo = Repository(self.root)
        blob = sources.read_pinned_blob(repo, repo.revision, "app.py")
        selected = "heading = 'old'\r\n"
        typed = {
            "path": "app.py",
            "blob": blob["blob"],
            "start_line": 2,
            "end_line": 2,
            "expected_sha256": hashlib.sha256(selected.encode("utf-8")).hexdigest(),
            "replacement": "heading = 'new'\n",
        }
        recipe = {
            "version": 1,
            "image": "python:3.12-slim",
            "argv": ["python3", "-I", "-m", "http.server", "8765", "--bind", "127.0.0.1"],
            "port": 8765,
            "health_path": "/",
            "checks": [
                {"id": "static", "category": "static", "description": "Static check.",
                 "argv": ["python3", "-I", "-c", "pass"]},
                {"id": "acceptance", "category": "acceptance", "description": "Acceptance check.",
                 "argv": ["python3", "-I", "-c", "pass"]},
                {"id": "red-team", "category": "red_team", "description": "Red team check.",
                 "argv": ["python3", "-I", "-c", "pass"]},
            ],
        }
        normalized_recipe = workflow.preview.normalize_recipe(recipe)
        digest = workflow._canonical_digest(normalized_recipe)

        class TypedAgent:
            sequence = 0

            def respond(self, stage, role, _instructions, _data, _schema):
                self.sequence += 1
                metadata = {"session_id": f"typed-range-{stage}-{role}-{self.sequence}"}
                if stage == "issue_triage" and role == "worker":
                    return ({
                        "decision": "adopt",
                        "rationale": "The local typed-edit fixture is in scope.",
                        "reasons": ["The synthetic issue identifies one observable edit."],
                        "dependencies": [],
                        "estimate_minutes": 10,
                        "reconsideration": "Revisit if the local fixture changes.",
                    }, metadata)
                if stage == "issue_triage" and role == "reviewer":
                    return ({
                        "verdict": "PASS",
                        "decision": "adopt",
                        "rationale": "The independent synthetic review supports adoption.",
                    }, metadata)
                if stage == "implement" and role == "worker":
                    return ({"summary": "Update one anchored line.", "edits": [typed]}, {
                        **metadata, "requested_model": "fixture", "requested_effort": "max",
                    })
                raise AssertionError((stage, role))

        factory = workflow.Factory(repo, TypedAgent(), recipe)
        run_id = factory.new_run()
        issue = {
            "number": 1,
            "title": "Update app heading",
            "body": "Edit app.py",
            "url": "https://github.com/example/project/issues/1",
            "state": "OPEN",
            "repository": "example/project",
        }
        factory.store.bind_issue(run_id, issue)
        decision = factory.triage_issue_intake(run_id)
        self.assertEqual(
            (decision["decision"], decision["status"], decision["review_verdict"]),
            ("adopt", "reviewed", "PASS"),
        )
        self.assertNotEqual(decision["worker_session_id"], decision["reviewer_session_id"])
        analysis = sources.analyze(repo, repo.revision)
        graph = sources.build_graph(analysis)
        graph["producer"] = {
            "kind": "deterministic_source",
            "operation": "build_graph",
        }
        state = factory.store.load(run_id)
        state["stages"]["analyze"]["artifact"] = analysis
        state["stages"]["graph"]["artifact"] = graph
        state["stages"]["requirements"]["artifact"] = {
            "summary": "Update heading.",
            "requirements": [
                {
                    "id": "REQ-001",
                    "text": "Update heading.",
                    "source": "issue",
                    "evidence_paths": ["app.py"],
                }
            ],
        }
        state["stages"]["spec"]["artifact"] = {
            "summary": "Change the heading.",
            "criteria": [],
            "acceptance_mapping_status": "evaluated",
            "recipe_digest": digest,
        }
        artifact = factory._implement(state, run_id)
        self.assertEqual(artifact["edits"], [{
            "path": "app.py", "content": "first line\r\nheading = 'new'\nlast line"
        }])
        self.assertEqual(
            workflow.branch.validate_edits(repo, repo.revision, artifact["edits"])[0]["content"],
            "first line\r\nheading = 'new'\nlast line",
        )


if __name__ == "__main__":
    unittest.main()
