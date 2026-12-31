import contextlib
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def _selected_paths(self, files, title, body, **options):
        for path, content in files.items():
            self.write(path, content)
        self.commit("selection fixture")
        repo = Repository(self.root)
        analysis = sources.analyze(repo, repo.revision)
        issue = {"title": title, "body": body}
        context = workflow._source_context(repo, repo.revision, analysis, issue, **options)
        self._with_content = {item["path"] for item in context if isinstance(item["content"], str)}
        return [item["path"] for item in context]

    def test_every_source_file_is_compared_by_content_for_the_code_slots(self):
        files = {f"docs/n{i}.md": "上映でコマを公開する。作画指示を表示する。\n" for i in range(8)}
        files.update({f"lib/u{i:02}.js": "export const a = 1\n" for i in range(70)})
        files["src/worker.js"] = "// " + "x" * 5000 + "\n// 上映 コマ 公開 作画指示 表示\n"
        paths = self._selected_paths(files, "上映でコマを公開するたびに作画指示を表示する", "")
        self.assertIn("src/worker.js", paths)
        self.assertIn("src/worker.js", self._with_content)

    def test_unmatched_source_sorting_before_documents_does_not_take_the_code_slots(self):
        files = {f"docs/n{i}.md": "上映でコマを公開する。作画指示を表示する。\n" for i in range(8)}
        files.update({f"app/a{i:02}.js": "export const a = 1\n" for i in range(8)})
        files.update({f".claude/h{i}.py": "a = 1\n" for i in range(8)})
        files["src/worker.js"] = "// 上映 コマ 公開 作画指示 表示\n"
        paths = self._selected_paths(files, "上映でコマを公開するたびに作画指示を表示する", "")
        self.assertIn("src/worker.js", paths)
        self.assertIn("src/worker.js", self._with_content)

    def test_code_slots_get_content_before_large_higher_ranked_documents(self):
        document = "上映でコマを公開する。作画指示を表示する。\n"
        document += "x" * (60_000 - len(document.encode("utf-8")))
        files = {f"docs/n{i}.md": document for i in range(8)}
        sources_text = "// 上映\n" + "y" * 20_000 + "\n"
        files.update({f"src/part{i}.js": sources_text for i in range(4)})
        for path, content in files.items():
            self.write(path, content)
        self.commit("large documents")
        repo = Repository(self.root)
        issue = {"title": "上映でコマを公開するたびに作画指示を表示する", "body": ""}

        context = workflow._source_context(repo, repo.revision, sources.analyze(repo, repo.revision), issue)

        content = {item["path"] for item in context if isinstance(item["content"], str)}
        self.assertLessEqual({f"src/part{i}.js" for i in range(4)}, content)
        self.assertTrue(any(path.startswith("docs/") for path in content))
        self.assertEqual(len(context), workflow.MAX_CONTEXT_FILES)
        self.assertLessEqual(
            len(workflow._json_text(context).encode("utf-8")), workflow.MAX_SOURCE_CONTEXT_JSON_BYTES
        )

    def test_source_the_previous_ranking_supplied_keeps_its_content(self):
        head = "// Fix screening reveal prompts per panel view should the\n"
        files = {"src/core.js": head + ("//" + "y" * 98 + "\n") * 1800}
        mentions = "Fix screening reveal prompts panel lib/h0.js lib/h1.js lib/h2.js lib/h3.js\n"
        files.update({f"docs/n{i}.md": mentions for i in range(8)})
        files.update({f"lib/h{i}.js": "// view\n" + ("//" + "y" * 98 + "\n") * 300 for i in range(4)})
        title, body = "Fix screening reveal prompts", "The screening view should reveal prompts per panel."

        paths = self._selected_paths(files, title, body)

        self.assertIn("src/core.js", self._with_content)
        self.assertTrue({"lib/h0.js", "lib/h1.js"} <= self._with_content)
        self.assertIn("lib/h3.js", paths)

    def test_retry_view_keeps_the_source_the_first_review_read(self):
        document = "上映でコマを公開する。作画指示を表示する。\n" + "x" * 60_000
        files = {f"docs/n{i}.md": document for i in range(8)}
        files.update({f"src/part{i}.js": "// 上映\n" + "y" * 20_000 + "\n" for i in range(4)})
        files["zz/extra.txt"] = "extra\n"
        for path, content in files.items():
            self.write(path, content)
        self.commit("retry view")
        repo = Repository(self.root)
        analysis = sources.analyze(repo, repo.revision)
        issue = {"title": "上映でコマを公開するたびに作画指示を表示する", "body": ""}
        first = workflow._source_context(repo, repo.revision, analysis, issue)
        read = {item["path"] for item in first if isinstance(item["content"], str)}
        factory = object.__new__(workflow.Factory)
        factory.repo, factory._self_host_grant = repo, None

        view, _displaced, _omitted = factory._analysis_retry_source_view(
            analysis, {"revision": repo.revision, "issue": issue}, None, first, ["zz/extra.txt"]
        )

        content = {item["path"] for item in view if isinstance(item["content"], str)}
        self.assertLessEqual({f"src/part{i}.js" for i in range(4)} | {"zz/extra.txt"}, content)
        self.assertLessEqual(read & {f"src/part{i}.js" for i in range(4)}, content)

    def test_retry_view_prefers_program_source_over_other_files_already_read(self):
        padding = ("y" * 99 + "\n")
        files = {
            f"docs/n{i}.md": "上映でコマを公開する。作画指示を表示する。\n" + padding * 500 for i in range(8)
        }
        files["src/a.js"] = "// JSON 上映 コマ\n" + padding * 300
        files["zz/extra.txt"] = padding * 1400
        for path, content in files.items():
            self.write(path, content)
        self.commit("large request")
        repo = Repository(self.root)
        analysis = sources.analyze(repo, repo.revision)
        issue = {"title": "上映でコマを公開するたびに作画指示を表示する", "body": "設定は JSON で保存する。"}
        first = workflow._source_context(repo, repo.revision, analysis, issue)
        self.assertIsInstance({item["path"]: item["content"] for item in first}["src/a.js"], str)
        factory = object.__new__(workflow.Factory)
        factory.repo, factory._self_host_grant = repo, None

        view, _displaced, _omitted = factory._analysis_retry_source_view(
            analysis, {"revision": repo.revision, "issue": issue}, None, first, ["zz/extra.txt"]
        )

        content = {item["path"] for item in view if isinstance(item["content"], str)}
        self.assertLessEqual({"src/a.js", "zz/extra.txt"}, content)

    def test_retry_view_keeps_the_document_the_issue_names(self):
        padding = "y" * 99 + "\n"
        files = {"docs/design.md": "screening reveal prompts design\n" + padding * 600}
        files.update({f"src/s{i}.js": "// screening reveal prompts\n" + padding * 400 for i in range(4)})
        files["zz/extra.txt"] = padding * 800
        for path, content in files.items():
            self.write(path, content)
        self.commit("named document")
        repo = Repository(self.root)
        analysis = sources.analyze(repo, repo.revision)
        issue = {"title": "Implement the screening reveal", "body": "Follow docs/design.md for the prompts."}
        first = workflow._source_context(repo, repo.revision, analysis, issue)
        factory = object.__new__(workflow.Factory)
        factory.repo, factory._self_host_grant = repo, None

        view, _displaced, _omitted = factory._analysis_retry_source_view(
            analysis, {"revision": repo.revision, "issue": issue}, None, first, ["zz/extra.txt"]
        )

        content = {item["path"] for item in view if isinstance(item["content"], str)}
        self.assertLessEqual({"docs/design.md", "zz/extra.txt"}, content)

    def test_source_sharing_one_word_does_not_take_every_place(self):
        files = {f"docs/n{i}.md": "上映でコマを公開する。作画指示を表示する。\n" for i in range(8)}
        files.update({f"app/a{i}.js": 'JSON.parse("{}")\n' for i in range(8)})
        files["src/worker.js"] = "// 上映 コマ 公開 作画指示 表示 JSON\n"

        paths = self._selected_paths(files, "上映でコマを公開するたびに作画指示を表示する", "設定は JSON で保存する。")

        self.assertIn("src/worker.js", paths)
        self.assertIn("src/worker.js", self._with_content)

    def test_large_source_of_the_previous_selection_is_not_displaced(self):
        files = {f"docs/n{i}.md": "Fix screening reveal prompts per panel view should the\n" for i in range(5)}
        files.update({f"docs/n{i}.md": "panel view\n" for i in range(5, 8)})
        files.update({f"lib/z{i}.js": "// view\n" for i in range(6)})
        files["src/big.js"] = "// Fix screening reveal prompts per panel\n" + ("//" + "y" * 98 + "\n") * 1400
        title, body = "Fix screening reveal prompts", "The screening view should reveal prompts per panel."
        previous = self._selected_paths(files, title, body, previous_ranking=True)
        self.assertIn("src/big.js", previous)
        repo = Repository(self.root)
        current = {
            item["path"]: item["content"] for item in workflow._source_context(
                repo, repo.revision, sources.analyze(repo, repo.revision), {"title": title, "body": body}
            )
        }
        self.assertIsInstance(current.get("src/big.js"), str)

    def test_path_followed_by_japanese_is_named_and_keeps_its_graph_neighbor(self):
        files = {f"docs/n{i}.md": "上映 コマ 公開 作画指示 表示\n" for i in range(9)}
        files.update({f"lib/u{i}.js": "// 上映 コマ 公開\n" for i in range(6)})
        files["src/__init__.py"] = ""
        files["src/focus.py"] = "from .neighbor import value\n"
        files["src/neighbor.py"] = "value = 1\n"
        paths = self._selected_paths(files, "上映でコマを公開する", "src/focus.pyを直して、作画指示を表示する。")
        self.assertEqual(paths[:2], ["src/focus.py", "src/neighbor.py"])
        self.assertGreaterEqual(sum(path.startswith(("src/", "lib/")) for path in paths), workflow.MIN_CODE_CONTEXT_FILES)

    def test_japanese_text_around_a_path_does_not_rename_it(self):
        files = {f"docs/n{i}.md": "panel\n" for i in range(9)}
        files.update({"worker.js": "a = 1\n", "src/画面.js": "a = 1\n"})
        for path, content in files.items():
            self.write(path, content)
        self.commit("japanese paths")
        repo = Repository(self.root)
        analysis = sources.analyze(repo, repo.revision)

        def first(body):
            issue = {"title": "panel", "body": body}
            return workflow._source_context(repo, repo.revision, analysis, issue)

        def named(body, path):
            return first(body)[0]["path"] == path

        self.assertTrue(named("worker.jsを直す", "worker.js"))
        paths = {"README", "README日本語.md"}
        explicit = lambda text: workflow._named_paths({}, paths, text, workflow._path_trailing)[0]
        self.assertEqual(explicit("`README日本語.md` を直す"), {"README日本語.md"})
        self.assertEqual(explicit("READMEを直す"), {"README"})
        self.assertEqual(explicit("README と README日本語.md"), paths)
        self.assertFalse(named("画面worker.js を直す", "worker.js"))
        self.assertTrue(named("src/画面.jsを直す", "src/画面.js"))
        self.assertFalse(named("src/画面.jsx を直す", "src/画面.js"))

    def test_japanese_issue_without_paths_still_receives_program_source(self):
        for index in range(10):
            self.write(f"docs/note{index}.md", "上映でコマを公開する。作画指示を表示する。src/worker.js\n")
        self.write("src/worker.js", "// " + "x" * 5000 + "\nexport const prompts = []\n")
        self.write("public/screening.js", "// 作画指示\n")
        self.write("test/room.test.mjs", "// 上映 コマ 公開 作画指示 表示\n")
        self.write(".claude/hooks/check.py", "# 上映 コマ 公開 作画指示 表示\n")
        self.commit("japanese documents")
        repo = Repository(self.root)
        analysis = sources.analyze(repo, repo.revision)
        issue = {"title": "上映でコマを公開するたびに作画指示を表示する", "body": "絵の下に自動で表示する。"}

        context = workflow._source_context(repo, repo.revision, analysis, issue)
        paths = [item["path"] for item in context]

        self.assertEqual(len(paths), workflow.MAX_CONTEXT_FILES)
        content = {item["path"] for item in context if isinstance(item["content"], str)}
        self.assertLessEqual({"src/worker.js", "public/screening.js", "test/room.test.mjs"}, content)
        named = {"title": "文書を直す", "body": " ".join(f"docs/note{index}.md を直す" for index in range(8))}
        self.assertEqual(
            [item["path"] for item in workflow._source_context(repo, repo.revision, analysis, named)],
            [f"docs/note{index}.md" for index in range(8)],
        )

    def test_ranking_terms_split_japanese_and_keep_identifiers(self):
        terms = workflow._ranking_terms("showDoneを上映中のコマで表示する panel_count café")
        self.assertLessEqual({"showDone", "上映中", "コマ", "表示", "panel_count", "café"}, terms)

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

        # Versions 1-3 predate full-file import records, so their analysis has none.
        legacy_analysis = {**analysis, "files": [
            {key: value for key, value in item.items() if key != "python_imports"}
            for item in analysis["files"]
        ]}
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
            workflow._validate_graph_review_artifact(legacy, legacy_analysis, repo.revision)
            with self.assertRaisesRegex(workflow.WorkflowError, "schema version"):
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

    def graph_at_head(self):
        repo = Repository(self.root)
        analysis = sources.analyze(repo, repo.revision)
        analysis.update(path_validation=sources.validate_committed_paths(repo, repo.revision),
                        producer={"kind": "deterministic_source", "operation": "analyze"})
        graph = sources.build_graph(analysis)
        graph["producer"] = {"kind": "deterministic_source", "operation": "build_graph"}
        return graph

    def test_graph_publication_replay_approval_and_conflict(self):
        self.write("app.py", "VALUE = 1\n")
        self.commit("publication fixture")
        repo = Repository(self.root)

        class Reviewer:
            def respond(self, stage, role, *_args):
                if role != "reviewer":
                    raise AssertionError(role)
                return ({"verdict": "PASS", "evidence": ["Reviewed fixture."],
                         "reason_code": "none", "feedback_ids": []},
                        {"session_id": f"publish-{stage}"})

        factory = workflow.Factory(repo, Reviewer())
        run_id = factory.new_run()
        factory.store.require_operator_approval(run_id, "graph")
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        path = self.root / "codekb" / "graphs" / "graph.json"
        self.assertFalse(path.exists())
        with self.assertRaises(knowledge.GraphPublicationError):
            factory.materialize_graph(run_id)
        factory.approve_stage(run_id, "graph")
        payload = path.read_bytes()
        document = json.loads(payload)
        self.assertNotIn("run_id", document)
        self.assertEqual(document["revision"], repo.revision)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "codekb/graphs/graph.json")
        self.assertEqual(self.git("diff", "--name-only"), "")
        self.assertEqual(self.git("ls-files", "--others", "--exclude-standard"), "")
        factory.run_stage(run_id, "graph")
        self.assertEqual(path.read_bytes(), payload)
        path.write_bytes(b"existing user data")
        with self.assertRaises(knowledge.GraphPublicationError):
            factory.run_stage(run_id, "graph")
        self.assertEqual(path.read_bytes(), b"existing user data")
        self.assertEqual(self.git("show", ":codekb/graphs/graph.json"), payload.decode().strip())

    def test_graph_history_replay_change_and_stale_attempt(self):
        self.write("app.py", "from lib import value\nRESULT = value()\n")
        self.write("lib.py", "def value():\n    return 1\n")
        self.commit("initial source")
        original = self.graph_at_head()
        path = self.root / "codekb/graphs/graph.json"
        relative = knowledge.materialize_graph(self.root, "a" * 32, original)
        self.assertEqual(relative, "codekb/graphs/graph.json")
        first = json.loads(path.read_bytes())
        self.assertNotIn("run_id", first)
        self.assertEqual(first["revision"], original["revision"])
        nested = dict(first)
        nested.pop("revision")
        self.assertNotIn('"revision"', json.dumps(nested))
        self.assertFalse((path.parent / ".gitignore").exists())
        self.assertEqual(path.read_text(), json.dumps(first, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        self.git("commit", "-m", "record graph")
        self.assertEqual(self.git("status", "--porcelain"), "")
        repo = Repository(self.root)
        analysis = sources.analyze(repo, repo.revision)
        self.assertNotIn("codekb/graphs/graph.json", [item["path"] for item in analysis["files"]])
        self.assertNotIn("codekb/graphs/graph.json",
                         json.dumps(analysis["summary"]))
        replay = self.graph_at_head()
        knowledge.materialize_graph(self.root, "b" * 32, replay)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(json.loads(path.read_bytes()), first)

        self.write("extra.py", "OTHER = 42\n")
        self.git("add", "extra.py")
        self.git("commit", "-m", "add source")
        changed = self.graph_at_head()
        knowledge.materialize_graph(self.root, "c" * 32, changed)
        second = json.loads(path.read_bytes())
        self.assertEqual(second["revision"], changed["revision"])
        for group in ("edges",):
            old_ids = {edge["id"] for edge in first[group]}
            new_ids = {edge["id"] for edge in second[group]}
            self.assertTrue(old_ids)
            self.assertTrue(old_ids <= new_ids)
        for old_nodes, new_nodes in (
            (first["nodes"], second["nodes"]),
            (first["symbol_graph"]["nodes"], second["symbol_graph"]["nodes"]),
        ):
            self.assertTrue({node["id"] for node in old_nodes} <= {node["id"] for node in new_nodes})
        old_symbol_ids = {edge["id"] for edge in first["symbol_graph"]["edges"]}
        new_symbol_ids = {edge["id"] for edge in second["symbol_graph"]["edges"]}
        self.assertTrue(old_symbol_ids)
        self.assertTrue(old_symbol_ids <= new_symbol_ids)
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.materialize_graph(self.root, "d" * 32, original)
        self.assertEqual(json.loads(path.read_bytes()), second)
        self.assertEqual(json.loads(self.git("show", ":codekb/graphs/graph.json")), second)

    def test_graph_staging_preserves_user_index_and_worktree(self):
        self.write("app.py", "VALUE = 1\n")
        self.write("partial.txt", "original\n")
        self.write("deleted.txt", "original\n")
        self.commit("index fixture")
        graph = self.graph_at_head()
        self.write("partial.txt", "staged\n")
        self.git("add", "partial.txt")
        self.write("partial.txt", "unstaged\n")
        (self.root / "deleted.txt").unlink()
        before = self.git("ls-files", "--stage", "--", "partial.txt", "deleted.txt")
        knowledge.materialize_graph(self.root, "a" * 32, graph)
        self.assertEqual(self.git("ls-files", "--stage", "--", "partial.txt", "deleted.txt"), before)
        self.assertEqual((self.root / "partial.txt").read_text(), "unstaged\n")
        self.assertFalse((self.root / "deleted.txt").exists())
        self.assertEqual(set(self.git("diff", "--cached", "--name-only").splitlines()),
                         {"partial.txt", "codekb/graphs/graph.json"})
        self.assertEqual(set(self.git("diff", "--name-only").splitlines()), {"partial.txt", "deleted.txt"})

    def test_graph_publication_preserves_user_graph_edits_and_staged_deletion(self):
        self.write("app.py", "VALUE = 1\n")
        self.commit("graph conflict fixture")
        graph = self.graph_at_head()
        knowledge.materialize_graph(self.root, "a" * 32, graph)
        self.git("commit", "-m", "record graph")
        path = self.root / "codekb/graphs/graph.json"
        path.write_text("user working edit", encoding="utf-8")
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.materialize_graph(self.root, "b" * 32, graph)
        self.assertEqual(path.read_text(), "user working edit")
        self.git("add", "codekb/graphs/graph.json")
        staged = self.git("ls-files", "--stage")
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.materialize_graph(self.root, "c" * 32, graph)
        self.assertEqual(self.git("ls-files", "--stage"), staged)
        self.assertEqual(path.read_text(), "user working edit")
        self.git("rm", "-f", "codekb/graphs/graph.json")
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.materialize_graph(self.root, "d" * 32, graph)
        self.assertFalse(path.exists())
        self.assertEqual(self.git("diff", "--cached", "--name-status"),
                         "D\tcodekb/graphs/graph.json")

    def test_graph_publication_rolls_back_when_index_replacement_fails(self):
        import os

        self.write("app.py", "VALUE = 1\n")
        self.commit("rollback fixture")
        path = self.root / "codekb/graphs/graph.json"
        original_replace = os.replace

        def fail_index_replace(src, dst, **kwargs):
            if Path(dst).name == "index":
                raise OSError("injected index replacement failure")
            return original_replace(src, dst, **kwargs)

        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    knowledge.materialize_graph(self.root, "a" * 32, self.graph_at_head())
                    self.git("commit", "-m", "record graph")
                    self.write("app.py", "VALUE = 2\n")
                    self.git("add", "app.py")
                    self.git("commit", "-m", "change source")
                graph = self.graph_at_head()
                old_graph = path.read_bytes() if path.exists() else None
                old_index = self.git("ls-files", "--stage")
                with patch.object(knowledge.os, "replace", side_effect=fail_index_replace):
                    with self.assertRaises(knowledge.KnowledgeError):
                        knowledge.materialize_graph(self.root, "b" * 32, graph)
                self.assertEqual(path.read_bytes() if path.exists() else None, old_graph)
                self.assertEqual(self.git("ls-files", "--stage"), old_index)
                self.assertFalse((self.root / ".git/index.lock").exists())

    def test_graph_publication_legacy_parallel_and_unsafe_paths(self):
        from concurrent.futures import ThreadPoolExecutor

        self.write("app.py", "VALUE = 1\n")
        self.commit("legacy publication fixture")
        graph = self.graph_at_head()
        graph.pop("symbol_graph")
        graph["schema_version"] = 2
        graph["summary"] = {key: graph["summary"][key]
                            for key in ("node_count", "edge_count", "omitted_edges")}
        with ThreadPoolExecutor(max_workers=8) as executor:
            paths = list(executor.map(lambda _: knowledge.materialize_graph(self.root, "a" * 32, graph), range(16)))
        self.assertEqual(set(paths), {"codekb/graphs/graph.json"})
        path = self.root / paths[0]
        self.assertEqual(json.loads(path.read_bytes())["graph_schema_version"], 2)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), paths[0])
        path.unlink()
        path.symlink_to(self.root / "app.py")
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.materialize_graph(self.root, "b" * 32, graph)
        self.assertEqual((self.root / "app.py").read_text(), "VALUE = 1\n")

    def test_graph_publication_refuses_noncanonical_and_user_deleted_paths(self):
        self.write("app.py", "VALUE = 1\n")
        self.write("codekb/graphs/.gitignore",
                   "/.gitignore\n/" + "[0-9a-f]" * 32 + ".json\n")
        self.commit("legacy marker")
        graph = self.graph_at_head()
        knowledge.materialize_graph(self.root, "a" * 32, graph)
        self.git("commit", "-m", "record graph")
        path = self.root / "codekb/graphs/graph.json"
        path.unlink()
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.materialize_graph(self.root, "b" * 32, graph)
        self.assertFalse(path.exists())
        (self.root / "codekb").rename(self.root / "CODEKB")
        with self.assertRaises(knowledge.KnowledgeError):
            knowledge.materialize_graph(self.root, "c" * 32, graph)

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

    def run_analyze_cli(self, *command):
        calls = []

        class NoCallAgent:
            def respond(self, stage, role, *_args):
                calls.append((stage, role))
                raise AssertionError("sensitive input reached the model")

        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(
                [*command, "--repo", str(self.root), "--allow-model-data"],
                factory_factory=lambda repo, *_args, **_kwargs: workflow.Factory(repo, NoCallAgent()),
            )
        self.assertEqual((code, calls), (1, []))
        self.assertNotIn("sensitive_files", stdout.getvalue())
        self.assertNotIn("sensitive_locations", stdout.getvalue())
        return stderr.getvalue()

    def assert_not_saved(self, run_id, *texts):
        """No saved run file, event or status may name the files."""
        repo = Repository(self.root)
        saved = b"".join(path.read_bytes() for path in repo.state_dir.rglob("*") if path.is_file())
        self.assertIn(b"no model payload was sent", saved)
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown), contextlib.redirect_stderr(shown):
            cli.main(["status", "--repo", str(self.root), "--run", run_id])
        self.assertIn("sensitive_path", shown.getvalue())
        for text in texts:
            self.assertNotIn(text.encode("utf-8"), saved)
            self.assertNotIn(text, shown.getvalue())

    def test_sensitive_source_stop_names_files_and_reasons_but_no_content(self):
        secret_value = "AbC123" + "-_secret_value"
        self.write("src/settings_fixture.py", "# neighbour line\nAPI_" + 'KEY = "' + secret_value + '"\n')
        self.write("config/service.env", "DB_PASS" + "WORD=private-setting\n")
        self.write("README.md", "Ordinary safe text.\n")
        self.commit("two sensitive files")
        expected = [
            {"path": "config/service.env", "reason": "sensitive_name"},
            {"path": "src/settings_fixture.py", "reason": "obvious_secret_content"},
        ]

        error = json.loads(started := self.run_analyze_cli("start"))
        self.assertEqual(error["reason_code"], "sensitive_path")
        self.assertEqual(error["sensitive_files"], expected)
        self.assertEqual(error["sensitive_locations"], [
            {"file_index": 1, "line": 2, "column": 1, "category": "quoted_credential"},
        ])
        self.assertEqual(error["sensitive_files_not_shown"], 0)
        advice = error["next_action"]
        self.assertLess(advice.index("remove the file or the value from Git"), advice.index("ename"))
        self.assertIn("replace the credential at its issuer", advice)
        self.assertIn("Never rename a file or split a value to get a real credential past", advice)
        self.assertIn("only after you have opened it and confirmed that it holds no credential", advice)
        self.assertIn("its content can then be sent to the model", advice)
        self.assertIn("only if the value is synthetic", advice)
        self.assertIn("start a new run", error["next_action"])

        # The same list is available again by running the stage, not from status.
        again = self.run_analyze_cli("stage", "analyze", "--run", error["run_id"])
        self.assertEqual(json.loads(again)["sensitive_files"], expected)
        self.assertEqual(json.loads(again)["sensitive_locations"], error["sensitive_locations"])
        for text in (secret_value, "neighbour", "private-setting", "API_" + "KEY", "README.md"):
            self.assertNotIn(text, started + again)
        self.assert_not_saved(error["run_id"], "settings_fixture", "service.env", secret_value)

        # The advice works and keeps the real value out: remove that file, split only the synthetic value.
        self.write("src/settings_fixture.py", 'VALUE = "AbC" + "123"\n')
        self.git("rm", "--cached", "config/service.env")
        self.write(".gitignore", "*.env\n")
        self.commit("follow the advice")
        analysis = sources.analyze(Repository(self.root), "HEAD")
        self.assertNotIn("sensitive_name", analysis["summary"]["omissions"])
        self.assertNotIn("obvious_secret_content", analysis["summary"]["omissions"])
        self.assertNotIn("private-setting", json.dumps(analysis))

    def test_sensitive_locations_for_synthetic_fixture_and_token_shape_are_terminal_only(self):
        fixture = "to" + "ken: 'replacement'"
        shaped = "ghp_" + "B" * 32
        self.write("a.js", "const obj = { " + fixture + " };\n")
        self.write("b.txt", "adjacent-text\n" + shaped)
        self.commit("synthetic forms")
        self.write("a.js", "a different working copy")
        raw = self.run_analyze_cli("start")
        error = json.loads(raw)
        self.assertEqual(error["reason_code"], "sensitive_path")
        self.assertEqual(error["sensitive_locations"], [
            {"file_index": 0, "line": 1, "column": 15, "category": "quoted_credential"},
            {"file_index": 1, "line": 2, "column": 1, "category": "recognizable_token"},
        ])
        for text in ("replacement", shaped, "adjacent-text", "const obj"):
            self.assertNotIn(text, raw)
        self.assert_not_saved(error["run_id"], "sensitive_locations", "quoted_credential",
                              "recognizable_token", "replacement", shaped, "adjacent-text")

    def test_sensitive_locations_reject_untrusted_or_unavailable_details(self):
        files = [("a.js", "obvious_secret_content")]
        error = workflow.SensitiveSourcePreflightError("blocked", files)
        del error.sensitive_locations  # Existing exceptions can have paths alone.
        self.assertNotIn("sensitive_locations", cli._sensitive_source_files(error))
        for detail in ((1, 1, "unexpected"), (True, 1, "quoted_credential"),
                       (1, 0, "quoted_credential"), (1, sources.MAX_BLOB_BYTES + 1, "quoted_credential"),
                       (1, "text", "quoted_credential"), (1, 1, "quoted_credential", "text")):
            error.sensitive_locations = {"a.js": detail}
            self.assertNotIn("sensitive_locations", cli._sensitive_source_files(error))
        hidden = "ghp_" + "B" * 32 + ".js"
        error.sensitive_files = [(hidden, files[0][1])] + [(f"{i}.pem", "sensitive_name") for i in range(19)] + files
        error.sensitive_locations = {path: (1, 1, "quoted_credential") for path, _ in error.sensitive_files}
        result = cli._sensitive_source_files(error)
        self.assertNotIn("sensitive_locations", result)
        self.assertNotIn(hidden, json.dumps(result))
        self.assertEqual(result["sensitive_files_not_shown"], 1)

    def test_paths_with_a_credential_anywhere_in_the_name_are_withheld(self):
        random = "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
        aws = "AK" + "IA" + "Q3EGXAMPLE7T2B9Z"
        for path in (
            f"backup_ghp_{random}.pem",
            f"old/x_github_pat_{random}/a.pem",
            f"sk-live_{aws}.pem",
            f"my_{aws}.pem",
            f"key_sk_live_{random[:24]}.pem",
            f"copy_AIza{random[:35]}.pem",
            f"copy_xoxb-{random}.pem",
            f"copy_eyJ{random}.eyJ{random}.{random}.pem",
            "password=hunter2hunter2.pem",
            "DB_PASS" + "WORD=hunter2.env",
            "api-key:hunter2/x.pem",
            "https:user:hunter2@host.pem",
        ):
            with self.subTest(path=path):
                self.assertEqual(
                    cli._sensitive_file_path(path), "(path withheld: the name itself looks like a credential)"
                )
        for path in (
            "config/service.env", "certs/server.pem", "app/password_reset.py", "docs/task-management-guide-2024/token.txt",
            "sk-learn-model-tokens/token.json", "src/api_key/secrets.yaml", "日本/鍵.pem",
        ):
            with self.subTest(path=path):
                self.assertEqual(cli._sensitive_file_path(path), path)

    def test_blank_characters_in_a_name_are_shown_as_escapes(self):
        for code in (0x3164, 0x115F, 0x1160, 0xFFA0, 0x2800, 0x034F, 0xFE0F, 0x200B, 0x00A0, 0xE0100):
            with self.subTest(code=hex(code)):
                shown = cli._sensitive_file_path(f"a{chr(code)}.pem")
                self.assertEqual(shown, "a" + chr(code).encode("unicode_escape").decode() + ".pem")
                self.assertTrue(shown.isascii())

    def test_sensitive_file_list_is_bounded_in_number_and_length(self):
        long_path = "/".join(["d" * 100] * 3) + "/last.pem"
        self.write(long_path, "x\n")
        for index in range(24):
            self.write(f"z{index:02}/token.txt", "x\n")
        self.commit("many sensitive names")
        # Ordinary omissions must not push the sensitive files out of the list.
        with patch.object(sources, "MAX_OMISSION_DETAILS", 0):
            error = json.loads(self.run_analyze_cli("start"))
        self.assertEqual(len(error["sensitive_files"]), 20)
        self.assertEqual(error["sensitive_files_not_shown"], 5)
        shown = error["sensitive_files"][0]["path"]
        self.assertEqual(len(shown), 200)
        self.assertTrue(shown.startswith("...") and shown.endswith("/last.pem"))

    @unittest.skipIf(os.name == "nt", "Windows file names cannot hold control characters")
    def test_sensitive_file_names_reach_the_terminal_without_control_characters_or_credentials(self):
        self.write("a\x1b[2Jb\nc\u202e\x9b日本.pem", "x\n")
        token = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
        self.assertTrue(sources._contains_obvious_secret(token))
        self.write(f"{token}.pem", "x\n")
        self.commit("hostile names")
        raw = self.run_analyze_cli("start")
        self.assertTrue(all(char.isprintable() for char in raw.rstrip("\n")))
        self.assertNotIn(token, raw)
        self.assertEqual(
            [item["path"] for item in json.loads(raw)["sensitive_files"]],
            [
                r"a\x1b[2Jb\nc\u202e\x9b日本.pem",
                "(path withheld: the name itself looks like a credential)",
            ],
        )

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

    def test_implement_accepts_original_text_edit_and_emits_validated_full_edits(self):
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
            "original": selected,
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


class PublicationGuardTests(unittest.TestCase):
    setUp = SourceWorkflowTests.setUp
    git = SourceWorkflowTests.git
    write = SourceWorkflowTests.write

    def setUp(self):
        SourceWorkflowTests.setUp(self)
        self.write("app.py", "value = 1\n")
        self.git("add", "app.py")
        self.git("commit", "-qm", "initial")
        self.revision = self.git("rev-parse", "HEAD")
        self.relative = "codekb/issues/issue-1.json"

    def publish(self, revision=None, value=1):
        def validate(doc):
            if set(doc) != {"revision", "value"}:
                raise knowledge.GraphPublicationError("invalid fixture")
            return doc["revision"]
        return knowledge.publish_asset(self.root, self.relative,
                                       {"revision": revision or self.revision, "value": value},
                                       validate_existing=validate)

    def test_future_revision_and_merge_state_rejected(self):
        self.write("app.py", "value = 2\n")
        self.git("add", "app.py")
        self.git("commit", "-qm", "next")
        future = self.git("rev-parse", "HEAD")
        self.git("reset", "--hard", self.revision)
        with self.assertRaises(knowledge.GraphPublicationError):
            self.publish(future)
        self.write(".git/MERGE_HEAD", self.revision + "\n")
        with self.assertRaises(knowledge.GraphPublicationError):
            self.publish()
        self.assertFalse((self.root / self.relative).exists())

    def test_special_index_flag_rejected(self):
        self.git("update-index", "--assume-unchanged", "app.py")
        with self.assertRaises(knowledge.GraphPublicationError):
            self.publish()

    def test_unrecognized_staged_and_working_edits_rejected(self):
        self.publish()
        self.git("commit", "-qm", "publish")
        self.write(self.relative, "user edit\n")
        with self.assertRaises(knowledge.GraphPublicationError):
            self.publish(value=2)
        self.git("add", self.relative)
        with self.assertRaises(knowledge.GraphPublicationError):
            self.publish(value=2)
        self.assertEqual((self.root / self.relative).read_text(), "user edit\n")

    def test_staged_factory_update_and_unchanged_index(self):
        self.publish()
        self.publish(value=2)
        before = (self.root / ".git/index").read_bytes()
        self.publish(value=2)
        self.assertEqual(before, (self.root / ".git/index").read_bytes())
        self.assertEqual(json.loads((self.root / self.relative).read_text())["value"], 2)


    def test_retry_repairs_a_receipt_that_could_not_be_saved(self):
        real_replace = os.replace

        def fail_metadata(source, target, *args, **kwargs):
            if str(source).startswith(".metadata-"):
                raise OSError("synthetic receipt failure")
            return real_replace(source, target, *args, **kwargs)

        with patch.object(knowledge.os, "replace", fail_metadata), self.assertRaises(knowledge.GraphPublicationError):
            self.publish()
        self.assertIn(self.relative, self.git("diff", "--cached", "--name-only"))
        self.publish()
        self.publish(value=2)
        self.assertEqual(json.loads((self.root / self.relative).read_text())["value"], 2)


class GraphPublicationPathTests(unittest.TestCase):
    def setUp(self):
        self.fixture = SourceWorkflowTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.write("app.py", "VALUE = 1\n")
        self.fixture.commit("publication paths")
        self.graph = self.fixture.graph_at_head()

    def assert_root_unlocked(self):
        import fcntl
        import os

        fd = os.open(self.fixture.root, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertFalse(knowledge._publication_queues)
        finally:
            os.close(fd)

    def test_cleanup_unlink_failure_preserves_primary_and_releases_root(self):
        original_git = sources.git_run
        original_unlink = Path.unlink

        def fail_git(root, *args, **kwargs):
            if "ls-files" in args and "--debug" in args:
                raise sources.SourceError("synthetic failure")
            return original_git(root, *args, **kwargs)

        def fail_unlink(path, *args, **kwargs):
            if path.name == "index.lock":
                raise OSError("synthetic cleanup failure")
            return original_unlink(path, *args, **kwargs)

        with patch.object(sources, "git_run", side_effect=fail_git), patch.object(Path, "unlink", fail_unlink):
            with self.assertRaisesRegex(knowledge.GraphPublicationError, "Publication failed") as error:
                knowledge.materialize_graph(self.fixture.root, "a" * 32, self.graph)
        self.assertIn("Publication cleanup failed: OSError", error.exception.__notes__)
        self.assert_root_unlocked()
        # The deliberately failed unlink leaves a lock for the operator to remove.
        (self.fixture.root / ".git/index.lock").unlink()
        knowledge.materialize_graph(self.fixture.root, "a" * 32, self.graph)

    def test_cleanup_close_failure_is_reported_and_releases_turn(self):
        import os

        original_close = os.close
        root_stat = self.fixture.root.stat()
        failed = []

        def fail_root_close(fd):
            info = os.fstat(fd)
            is_root = (info.st_dev, info.st_ino) == (root_stat.st_dev, root_stat.st_ino)
            original_close(fd)
            if is_root and not failed:
                failed.append(True)
                raise OSError("synthetic close failure")

        with patch.object(knowledge.os, "close", side_effect=fail_root_close):
            try:
                raise ValueError("synthetic outer exception")
            except ValueError:
                with self.assertRaisesRegex(OSError, "synthetic close failure"):
                    knowledge.materialize_graph(self.fixture.root, "a" * 32, self.graph)
        self.assertTrue(failed)
        self.assert_root_unlocked()
        knowledge.materialize_graph(self.fixture.root, "a" * 32, self.graph)

    def test_forked_queue_does_not_release_parent_ticket(self):
        import os
        import time

        fd = os.open(self.fixture.root, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        turn = knowledge._publication_turn(fd, time.monotonic() + 5)
        try:
            with patch.object(knowledge, "_publication_queues", {}):
                knowledge._release_publication_turn(turn)
                self.assertFalse(knowledge._publication_queues)
        finally:
            knowledge._release_publication_turn(turn)

    def test_publication_waits_for_the_queue_and_for_another_process(self):
        import fcntl
        import os
        import time

        real_turn, real_clock = knowledge._publication_turn, time.monotonic
        fd = os.open(self.fixture.root, os.O_RDONLY)
        self.addCleanup(os.close, fd)

        def publish():
            return knowledge.materialize_graph(self.fixture.root, "a" * 32, self.graph)

        held = real_turn(fd, real_clock() + 5)
        try:
            with patch.object(
                knowledge, "_publication_turn", side_effect=lambda root, _deadline: real_turn(root, real_clock() + 0.1)
            ), self.assertRaisesRegex(knowledge.GraphPublicationError, "Another publisher"):
                publish()
        finally:
            knowledge._release_publication_turn(held)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with patch.object(knowledge.time, "monotonic", side_effect=lambda: real_clock() * 50), self.assertRaisesRegex(
                knowledge.GraphPublicationError, "Another publisher"
            ):
                publish()
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertFalse((self.fixture.root / ".git/index.lock").exists())
        publish()

    def test_publication_turn_fifo_timeout_cleanup_and_distinct_roots(self):
        import os
        import threading
        import time

        fd = os.open(self.fixture.root, os.O_RDONLY)
        other_fd = os.open(self.fixture.root.parent, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        self.addCleanup(os.close, other_fd)
        first = knowledge._publication_turn(fd, time.monotonic() + 15)
        acquired = []
        errors = []

        def wait_for_turn(number, timeout):
            try:
                turn = knowledge._publication_turn(fd, time.monotonic() + timeout)
                try:
                    acquired.append(number)
                finally:
                    knowledge._release_publication_turn(turn)
            except knowledge.GraphPublicationError:
                errors.append(number)

        threads = []
        try:
            for number in range(3):
                thread = threading.Thread(target=wait_for_turn, args=(number, 2 if number == 1 else 15))
                thread.start()
                threads.append(thread)
                deadline = time.monotonic() + 5
                while True:
                    with knowledge._publication_condition:
                        size = len(knowledge._publication_queues.get(first[0], []))
                    if size == number + 2:
                        break
                    if time.monotonic() >= deadline:
                        self.fail("publication waiter did not enqueue")
                    time.sleep(0.001)
            other = knowledge._publication_turn(other_fd, time.monotonic() + 1)
            knowledge._release_publication_turn(other)
            threads[1].join(5)
            self.assertEqual(errors, [1])
        finally:
            knowledge._release_publication_turn(first)
            for thread in threads:
                thread.join(5)
        self.assertEqual(acquired, [0, 2])
        self.assertNotIn(first[0], knowledge._publication_queues)

    def test_administrative_paths_batched_and_identical_commits_skip_ancestry(self):
        calls = []
        original = sources.git_run

        def record(root, *args, **kwargs):
            calls.append(args)
            return original(root, *args, **kwargs)

        with patch.object(sources, "git_run", side_effect=record):
            knowledge.materialize_graph(self.fixture.root, "a" * 32, self.graph)
            knowledge.materialize_graph(self.fixture.root, "b" * 32, self.graph)
        queries = [args for args in calls if "--git-path" in args]
        self.assertEqual(len(queries), 2)
        self.assertTrue(all(args.count("--git-path") == 7 for args in queries))
        self.assertFalse(any("merge-base" in args for args in calls))

    def test_malformed_administrative_paths_fail_closed(self):
        original = sources.git_run
        for corruption in ("extra_line", "relative", "control", "invalid_utf8", "wrong_name"):
            with self.subTest(corruption=corruption):
                def corrupt(root, *args, **kwargs):
                    result = original(root, *args, **kwargs)
                    if "--git-path" not in args:
                        return result
                    lines = result.stdout.split(b"\n")
                    if corruption == "extra_line":
                        lines.insert(0, b"/tmp/extra")
                    elif corruption == "relative":
                        lines[0] = b"index"
                    elif corruption == "control":
                        lines[0] = b"/tmp/\t/index"
                    elif corruption == "invalid_utf8":
                        lines[0] = b"/tmp/\xff/index"
                    else:
                        lines[0] = b"/tmp/other"
                    return subprocess.CompletedProcess(result.args, result.returncode, b"\n".join(lines))

                with patch.object(sources, "git_run", side_effect=corrupt):
                    with self.assertRaisesRegex(knowledge.GraphPublicationError, "unsafe administrative paths"):
                        knowledge.materialize_graph(self.fixture.root, "a" * 32, self.graph)
                self.assertFalse((self.fixture.root / ".git/index.lock").exists())

    def test_linked_worktree_uses_its_own_index_and_preserves_partial_stage(self):
        root = self.fixture.root
        linked = root.parent / "linked worktree"
        self.fixture.git("worktree", "add", "--detach", str(linked), "HEAD")

        def git(*args):
            return subprocess.run(["git", "-C", str(linked), *args], check=True, capture_output=True).stdout

        (linked / "other.txt").write_text("staged\n")
        git("add", "other.txt")
        (linked / "other.txt").write_text("unstaged\n")
        knowledge.materialize_graph(linked, "a" * 32, self.graph)
        self.assertEqual(git("show", ":other.txt"), b"staged\n")
        self.assertEqual((linked / "other.txt").read_text(), "unstaged\n")
        self.assertEqual(self.fixture.git("diff", "--cached", "--name-only"), "")
        self.assertIn(b"codekb/graphs/graph.json", git("diff", "--cached", "--name-only"))


if __name__ == "__main__":
    unittest.main()
