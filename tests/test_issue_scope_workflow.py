"""Synthetic end-to-end coverage for declared issue file scope."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from factory import cli, workflow
from factory.sources import Repository
from factory.workflow import Factory
from test_workflow import FixtureAgents, recipe
from test_workflow import stops_at_a_block


# Legacy expressions are a bounded-input oracle only. Never use them for issue bodies.
_LEGACY_SCOPE_TOKENS = re.compile(
    r"`(?P<code>[^\`\n]+)`|"
    r"(?<![\w./:@])(?P<plain>/?(?:[\w.~*?+\[\]-]+/)+"
    r"(?:[\w~*?+\[\]-]+\.[\w~*?+\[\]-]+|[A-Za-z0-9_.~*?+\[\]-]*)|"
    r"[\w~*?+\[\]-]+\.[\w~*?+\[\]-]+)", re.UNICODE,
)
_LEGACY_SCOPE_LINKS = re.compile(r"\[[^\]\n]*\]\([^)]*\)")
_LEGACY_SCOPE_URLS = re.compile(r"(?:https?://|ssh://|git@)[^\s`<>]+", re.IGNORECASE)


class IssueScopeWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        # Keep Git configuration, credentials and application state local to the fixture.
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.root),
            "TMPDIR": str(self.root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.env = patch.dict(os.environ, env, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.residue = patch.object(
            workflow.preview, "run_residue",
            return_value={"status": "absent", "active": 0, "expired": 0},
        )
        self.residue.start()
        self.addCleanup(self.residue.stop)
        self.repo_root = self.root / "repo"
        self.repo_root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.name", "Synthetic Fixture")
        self.git("config", "user.email", "fixture@example.invalid")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo_root), *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
        ).stdout.decode("utf-8").strip()

    def write(self, path, text):
        target = self.repo_root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def commit(self):
        self.git("add", "--all")
        self.git("commit", "-m", "synthetic fixture")

    def prepare(self, files, body, *, title="Update documentation", body_ranges=None):
        for path, text in files.items():
            self.write(path, text)
        self.commit()
        fixture = self.root / "issue.json"
        fixture.write_text(json.dumps({
            "number": 7, "title": title, "body": body, "state": "OPEN",
            "url": "https://github.com/example/project/issues/7",
            "repository": "example/project",
        }, ensure_ascii=False), encoding="utf-8")
        agents = FixtureAgents()
        agents.scoped_source_path = "docs/knowledge/file_00.md"
        factory = Factory(Repository(self.repo_root), agents, recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", fixture)
        decision = factory.triage_issue_intake(run_id, body_ranges=body_ranges)
        self.assertEqual(decision["status"], "reviewed")
        self.assertEqual(decision["decision"], "adopt")
        return factory, agents, run_id

    def cli(self, factory, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(
                [*args, "--repo", str(self.repo_root)],
                factory_factory=lambda *_args, **_kwargs: factory,
            )
        return code, stdout.getvalue(), stderr.getvalue()

    def stage(self, factory, run_id, stage, *args):
        return self.cli(factory, "stage", stage, "--run", run_id, "--allow-model-data", *args)

    @staticmethod
    def files(count):
        return {f"docs/knowledge/file_{i:02}.md": f"Document {i}\n" for i in range(count)}

    def test_eight_declared_files_reach_each_worker_and_reviewer_from_pinned_tree(self):
        files = self.files(8)
        files.update({f"noise/file_{i:02}.txt": f"unrelated {i}\n" for i in range(12)})
        factory, agents, run_id = self.prepare(files, "Update all files under `docs/knowledge/`.")
        self.write("docs/knowledge/file_00.md", "DIRTY_WORKTREE_ONLY\n")
        self.write("docs/knowledge/new.md", "UNTRACKED_ONLY\n")
        for stage in ("requirements", "spec", "implement"):
            code, stdout, stderr = self.stage(factory, run_id, stage)
            self.assertEqual(code, 0, (stdout, stderr))
        expected = sorted(self.files(8))
        for stage, role, key in (
            ("requirements", "worker", "source_files"),
            ("requirements", "reviewer", "pinned_source_files"),
            ("implement", "worker", "source_files"),
            ("implement", "reviewer", "pinned_source_files"),
        ):
            with self.subTest(stage=stage, role=role):
                call = next(c for c in agents.calls if c["stage"] == stage and c["role"] == role)
                data = call["data"] if role == "worker" else call["data"]["prerequisites"]
                sources = data[key]
                self.assertEqual([item["path"] for item in sources], expected)
                self.assertTrue(all(isinstance(item["content"], str) for item in sources))
                encoded = json.dumps(call["data"], ensure_ascii=False)
                self.assertNotIn("DIRTY_WORKTREE_ONLY", encoded)
                self.assertNotIn("UNTRACKED_ONLY", encoded)
        self.assertEqual(self.git("diff", "--name-only"), "docs/knowledge/file_00.md")
        self.assertEqual(self.git("ls-files", "--others", "--exclude-standard"), "docs/knowledge/new.md")

    def test_ninth_file_stops_requirements_before_any_stage_agent_and_is_visible_in_status(self):
        factory, agents, run_id = self.prepare(
            self.files(9), "Update all files under `docs/knowledge/`."
        )
        before = len(agents.calls)
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        self.assertEqual(code, 1, (stdout, stderr))
        self.assertEqual(len(agents.calls), before)
        failure = json.loads(stderr)
        self.assertEqual(failure["reason_code"], "issue_scope_incomplete")
        diagnostic = failure["scope_diagnostic"]
        self.assertEqual(diagnostic["reason_code"], "context_limit")
        self.assertEqual(diagnostic["matched_count"], 9)
        self.assertEqual(diagnostic["omitted_count"], 1)
        self.assertEqual(diagnostic["omitted_paths"], ["docs/knowledge/file_08.md"])
        self.assertIn("next_action", failure)
        code, stdout, stderr = self.cli(factory, "status", "--run", run_id)
        self.assertEqual(code, 0, stderr)
        status = json.loads(stdout)["status"]["stages"]["requirements"]
        self.assertEqual(status["failure_class"], "issue_scope_incomplete")
        self.assertEqual(status["scope_diagnostic"], diagnostic)
        self.assertEqual(status["history"][-1]["scope_diagnostic"], diagnostic)
        code, stdout, stderr = self.stage(factory, run_id, "implement")
        self.assertNotEqual(code, 0, (stdout, stderr))
        self.assertEqual(len(agents.calls), before)

    def test_globs_are_component_scoped_recursive_and_deduplicated(self):
        files = {
            "docs/knowledge/file_00.md": "one\n",
            "docs/knowledge/file_01.md": "two\n",
            "docs/knowledge/nested/file_02.md": "three\n",
            "docs/knowledge/nested/deeper/file_03.md": "four\n",
            "docs/knowledge/file_010.md": "not a single character\n",
            "docs/knowledge/nested/other.txt": "not markdown\n",
            "outside/file_04.md": "outside\n",
        }
        factory, agents, run_id = self.prepare(
            files, "Update `docs/knowledge/file_0?.md` and `docs/knowledge/**/file_0?.md`."
        )
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        self.assertEqual(code, 0, (stdout, stderr))
        call = next(c for c in agents.calls if c["stage"] == "requirements" and c["role"] == "worker")
        # Existing ranking may fill unused context slots after required paths.
        required = sorted(path for path in files if path.startswith("docs/knowledge/") and path.endswith(
            ("file_00.md", "file_01.md", "file_02.md", "file_03.md")
        ))
        self.assertEqual([item["path"] for item in call["data"]["source_files"]][:len(required)], required)

    @stops_at_a_block
    def test_implement_prompts_do_not_expect_execution_results(self):
        factory, agents, run_id = self.prepare(self.files(1), "Update `docs/knowledge/`.")
        agents.block_once = {"implement"}
        respond = agents.respond

        def revised(stage, role, instructions, data, schema):
            response, metadata = respond(stage, role, instructions, data, schema)
            if (stage, role) == ("implement", "worker"):
                # A retry must not replay the blocked candidate.
                response["edits"][0]["content"] = f"Revision {len(agents.calls)}\n"
            return response, metadata

        agents.respond = revised
        for stage in ("requirements", "spec"):
            code, stdout, stderr = self.stage(factory, run_id, stage)
            self.assertEqual(code, 0, (stdout, stderr))
        code, stdout, stderr = self.stage(factory, run_id, "implement")
        self.assertNotEqual(code, 0, (stdout, stderr))
        code, stdout, stderr = self.stage(
            factory, run_id, "implement", "--retry-reason", "review_feedback_applied"
        )
        self.assertEqual(code, 0, (stdout, stderr))
        calls = [c for c in agents.calls if c["stage"] == "implement"]
        self.assertEqual([c["role"] for c in calls], ["worker", "reviewer", "worker", "reviewer"])
        for worker in calls[::2]:
            self.assertIn("You cannot execute checks or tests here", worker["instructions"])
        for reviewer in calls[1::2]:
            self.assertIn("is not by itself a reason to BLOCK", reviewer["instructions"])
            self.assertIn("Do not assume the configured checks exercise", reviewer["instructions"])
            self.assertIn("BLOCK for missing or wrong tests or code", reviewer["instructions"])
        self.assertNotIn("only open point", calls[1]["instructions"])
        self.assertIn("prior_block_obligation", calls[3]["data"])
        self.assertIn("only open point", calls[3]["instructions"])
        for call in agents.calls:
            if call["stage"] != "implement":
                self.assertNotIn("is not by itself a reason to BLOCK", call["instructions"])

    @stops_at_a_block
    def test_implement_prompts_promise_no_later_check_without_configured_checks(self):
        factory, agents, run_id = self.prepare(self.files(1), "Update `docs/knowledge/`.")
        factory.recipe = factory.recipe_digest = None
        agents.block_once = {"implement"}
        respond = agents.respond

        def revised(stage, role, instructions, data, schema):
            response, metadata = respond(stage, role, instructions, data, schema)
            if (stage, role) == ("spec", "worker"):
                for criterion in response["criteria"]:
                    criterion["check_ids"] = []  # No recipe, so no IDs to name.
            if (stage, role) == ("implement", "worker"):
                response["edits"][0]["content"] = f"Revision {len(agents.calls)}\n"
            return response, metadata

        agents.respond = revised
        for stage in ("requirements", "spec"):
            code, stdout, stderr = self.stage(factory, run_id, stage)
            self.assertEqual(code, 0, (stdout, stderr))
        code, stdout, stderr = self.stage(factory, run_id, "implement")
        self.assertNotEqual(code, 0, (stdout, stderr))
        code, stdout, stderr = self.stage(
            factory, run_id, "implement", "--retry-reason", "review_feedback_applied"
        )
        self.assertEqual(code, 0, (stdout, stderr))
        calls = [c for c in agents.calls if c["stage"] == "implement"]
        self.assertEqual([c["role"] for c in calls], ["worker", "reviewer", "worker", "reviewer"])
        for call in calls:
            for phrase in ("verify stage", "execution results", "only open point"):
                self.assertNotIn(phrase, call["instructions"])

    def test_nontext_file_in_scope_stops_without_disclosing_content(self):
        files = self.files(1)
        files["docs/knowledge/opaque.dat"] = "BINARY_SENTINEL\0not text"
        factory, agents, run_id = self.prepare(files, "Update all files under `docs/knowledge/`.")
        before = len(agents.calls)
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        self.assertEqual(code, 1, (stdout, stderr))
        failure = json.loads(stderr)
        self.assertEqual(failure["reason_code"], "issue_scope_incomplete")
        self.assertEqual(failure["scope_diagnostic"]["reason_code"], "unsafe_or_unavailable")
        _, status, error = self.cli(factory, "status", "--run", run_id)
        for output in (stdout, stderr, status, error):
            self.assertNotIn("BINARY_SENTINEL", output)
        self.assertEqual(len(agents.calls), before)

    def test_scope_listing_failure_does_not_claim_no_model_was_called(self):
        for fail_on in (1, 2):
            with self.subTest(fail_on=fail_on):
                factory, agents, run_id = self.prepare(
                    {"docs/knowledge/file_00.md": f"Document {fail_on}\n"},
                    "Update all files under `docs/knowledge/`."
                )
                original = workflow._issue_scope_paths
                count = 0

                def failing(*args, **kwargs):
                    nonlocal count
                    count += 1
                    if count == fail_on:
                        with patch.object(workflow.sources, "git_run",
                                          side_effect=workflow.sources.SourceError("PRIVATE_LISTING_ERROR")):
                            return original(*args, **kwargs)
                    return original(*args, **kwargs)

                before = len(agents.calls)
                with patch.object(workflow, "_issue_scope_paths", side_effect=failing):
                    code, stdout, stderr = self.stage(factory, run_id, "requirements")
                self.assertEqual(code, 1, (stdout, stderr))
                calls = agents.calls[before:]
                self.assertEqual([(c["stage"], c["role"]) for c in calls],
                                 [] if fail_on == 1 else [("requirements", "worker")])
                failure = json.loads(stderr)
                self.assertEqual(failure["reason_code"], "issue_scope_incomplete")
                self.assertNotIn("No model was called", failure["message"])
                _, status, _ = self.cli(factory, "status", "--run", run_id)
                saved = json.loads(status)["status"]["stages"]["requirements"]
                self.assertEqual(saved["scope_diagnostic"], failure["scope_diagnostic"])
                self.assertEqual(saved["history"][-1]["scope_diagnostic"], failure["scope_diagnostic"])
                self.assertNotIn("PRIVATE_LISTING_ERROR", stderr + status)

    def test_unavailable_names_are_filtered_before_the_display_limit(self):
        hidden = [f"docs/knowledge/00-secret-{i:02}.txt" for i in range(25)]
        reasons = {
            **{path: "sensitive_name" for path in hidden},
            "docs/knowledge/hidden-content.md": "obvious_secret_content",
            "docs/knowledge/unknown.md": "unknown",
            "docs/knowledge/opaque.dat": "binary",
            "docs/knowledge/encoding.dat": "non_utf8_text",
            "docs/knowledge/large.dat": "blob_size_limit",
            "docs/knowledge/count.dat": "file_count_limit",
            "docs/knowledge/total.dat": "total_size_limit",
            "docs/knowledge/link.dat": "non_regular_file",
            **{f"docs/knowledge/visible-{i:02}.dat": "binary" for i in range(25)},
        }
        records = b"".join(
            f"100644 blob {'a' * 40} 1\t{path}\0".encode() for path in reasons
        )
        analysis = {"revision": "b" * 40, "files": [], "summary": {
            "omission_details": [{"path": path, "reason": reason} for path, reason in reasons.items()]
        }}
        issue = {"title": "Fixture", "body": "Update `docs/knowledge/`."}
        context = {"title": "Fixture", "body_included_ranges": [{"start": 0, "end": len(issue["body"])}]}
        with patch.object(workflow.sources, "git_run", return_value=SimpleNamespace(stdout=records)):
            with self.assertRaises(workflow.IssueScopeIncompleteError) as raised:
                workflow._issue_scope_paths(SimpleNamespace(root=self.repo_root), "b" * 40,
                                            analysis, issue, context, None)
        diagnostic = raised.exception.scope_diagnostic
        expected = sorted(path for path, reason in reasons.items() if reason in {
            "binary", "non_utf8_text", "blob_size_limit", "file_count_limit",
            "total_size_limit", "non_regular_file",
        })
        self.assertEqual(diagnostic["omitted_count"], len(reasons))
        self.assertGreater(len(expected), 20)
        self.assertEqual(diagnostic["omitted_paths"], expected[:20])
        allowed = "docs/knowledge/allowed.md"
        outside = "docs/knowledge/outside.md"
        analysis["files"] = [{"path": path, "blob": "a" * 40, "size": 1} for path in (allowed, outside)]
        records += b"".join(f"100644 blob {'a' * 40} 1\t{path}\0".encode() for path in (allowed, outside))
        with patch.object(workflow.sources, "git_run", return_value=SimpleNamespace(stdout=records)):
            with self.assertRaises(workflow.IssueScopeIncompleteError) as raised:
                workflow._issue_scope_paths(SimpleNamespace(root=self.repo_root), "b" * 40,
                                            analysis, issue, context, {allowed, expected[0]})
        diagnostic = raised.exception.scope_diagnostic
        self.assertEqual(diagnostic["reason_code"], "unsafe_or_unavailable")
        self.assertEqual(diagnostic["matched_count"], len(reasons) + 2)
        self.assertEqual(diagnostic["omitted_count"], len(reasons))
        self.assertEqual(diagnostic["omitted_paths"], [expected[0]])
        readable = b"".join(
            f"100644 blob {'a' * 40} 1\t{path}\0".encode() for path in (allowed, outside)
        )
        with patch.object(workflow.sources, "git_run", return_value=SimpleNamespace(stdout=readable)):
            with self.assertRaises(workflow.IssueScopeIncompleteError) as raised:
                workflow._issue_scope_paths(SimpleNamespace(root=self.repo_root), "b" * 40,
                                            analysis, issue, context, {allowed})
        self.assertEqual(raised.exception.scope_diagnostic, {
            "reason_code": "grant_boundary", "matched_count": 2,
            "omitted_count": 1, "omitted_paths": [],
        })

    def test_binary_unavailable_name_is_in_cli_and_saved_status(self):
        files = self.files(1)
        files["docs/knowledge/opaque.dat"] = "BINARY_SENTINEL\0not text"
        factory, agents, run_id = self.prepare(files, "Update `docs/knowledge/`.")
        before = len(agents.calls)
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        self.assertEqual(code, 1, (stdout, stderr))
        diagnostic = json.loads(stderr)["scope_diagnostic"]
        self.assertEqual(diagnostic["omitted_paths"], ["docs/knowledge/opaque.dat"])
        _, status, _ = self.cli(factory, "status", "--run", run_id)
        saved = json.loads(status)["status"]["stages"]["requirements"]
        self.assertEqual(saved["scope_diagnostic"], diagnostic)
        self.assertEqual(saved["history"][-1]["scope_diagnostic"], diagnostic)
        self.assertNotIn("BINARY_SENTINEL", stderr + status)
        self.assertEqual(len(agents.calls), before)

    def test_declared_read_failures_have_scoped_diagnostics_without_content(self):
        path = "docs/knowledge/file_00.md"
        for failure in ("git", "size", "binary", "utf8", "secret"):
            with self.subTest(failure=failure):
                factory, agents, run_id = self.prepare(
                    {path: failure.ljust(64, "X")}, "Update `docs/knowledge/`."
                )
                state = factory.store.load(run_id)
                oid = next(item["blob"] for item in state["stages"]["analyze"]["artifact"]["files"]
                           if item["path"] == path)
                original = workflow.sources.git_run
                source_context = workflow._source_context
                faults = 0

                def failing(root, *args, **kwargs):
                    nonlocal faults
                    if args == ("cat-file", "blob", oid):
                        faults += 1
                        if failure == "git":
                            raise workflow.sources.SourceError("PRIVATE_READ_ERROR")
                        raw = {
                            "size": b"short", "binary": b"\0" + b"X" * 63,
                            "utf8": b"\xff" + b"X" * 63,
                            "secret": (b"ghp_" + b"A" * 35).ljust(64, b"X"),
                        }[failure]
                        return SimpleNamespace(stdout=raw)
                    return original(root, *args, **kwargs)

                def scoped_context(*args, **kwargs):
                    with patch.object(workflow.sources, "git_run", side_effect=failing):
                        return source_context(*args, **kwargs)

                before = len(agents.calls)
                with patch.object(workflow, "_source_context", side_effect=scoped_context):
                    code, stdout, stderr = self.stage(factory, run_id, "requirements")
                self.assertEqual(code, 1, (stdout, stderr))
                self.assertEqual(faults, 1)
                failure_result = json.loads(stderr)
                self.assertEqual(failure_result.get("reason_code"), "issue_scope_incomplete")
                self.assertIn("Review scope_diagnostic", failure_result["next_action"])
                diagnostic = failure_result["scope_diagnostic"]
                self.assertEqual(diagnostic["reason_code"], "unsafe_or_unavailable")
                self.assertEqual(diagnostic["omitted_count"], 1)
                self.assertEqual(diagnostic["omitted_paths"], [] if failure == "secret" else [path])
                _, status, _ = self.cli(factory, "status", "--run", run_id)
                status_result = json.loads(status)["status"]
                saved = status_result["stages"]["requirements"]
                self.assertEqual(saved["failure_class"], "issue_scope_incomplete")
                self.assertEqual(saved["history"][-1]["scope_diagnostic"], diagnostic)
                self.assertEqual(status_result["stop_gate"]["guidance_code"], "issue_scope_incomplete")
                self.assertIn("Review scope_diagnostic", status_result["stop_gate"]["next_action"])
                self.assertNotIn("PRIVATE_READ_ERROR", stderr + status)
                self.assertNotIn("ghp_" + "A" * 35, stderr + status)
                self.assertEqual(len(agents.calls), before)

    def test_optional_and_business_only_read_failures_keep_their_existing_classification(self):
        path = "docs/knowledge/file_00.md"
        declared = "docs/knowledge/declared/file.md"
        for mode in ("optional", "business", "optional_with_declaration"):
            with self.subTest(mode=mode):
                files = {path: f"Safe document {mode}."}
                if mode == "optional_with_declaration":
                    files[declared] = "Declared document."
                body = "Update `docs/knowledge/declared/`." if mode == "optional_with_declaration" else "Update documentation."
                factory, _agents, run_id = self.prepare(files, body)
                state = factory.store.load(run_id)
                original = workflow.sources.git_run
                source_context = workflow._source_context
                faults = 0
                oid = next(item["blob"] for item in state["stages"]["analyze"]["artifact"]["files"]
                           if item["path"] == path)

                def failing(root, *args, **kwargs):
                    nonlocal faults
                    if args == ("cat-file", "blob", oid):
                        faults += 1
                        raise workflow.sources.SourceError("PRIVATE_READ_ERROR")
                    return original(root, *args, **kwargs)

                def scoped_context(*args, **kwargs):
                    with patch.object(workflow.sources, "git_run", side_effect=failing):
                        return source_context(*args, **kwargs)

                with patch.object(workflow, "_source_context", side_effect=scoped_context), patch.object(
                    factory, "_business_rule_source_paths", return_value=[path] if mode == "business" else []
                ):
                    with self.assertRaises(workflow.WorkflowError) as raised:
                        factory._issue_source_context(run_id, state, workflow._issue_context(state["issue"]))
                self.assertNotIsInstance(raised.exception, workflow.IssueScopeIncompleteError)
                self.assertEqual(faults, 1)
                self.assertIn("Selected pinned source blob could not be read", str(raised.exception))
                self.assertNotIn("PRIVATE_READ_ERROR", str(raised.exception))

    def test_sensitive_source_preflight_remains_in_force(self):
        self.write("docs/knowledge/file_00.md", "A safe document.\n")
        self.write("docs/knowledge/secrets.json", "synthetic sensitive fixture\n")
        self.write("docs/knowledge/hidden.md", "ghp_" + "A" * 35 + "\n")
        self.commit()
        agents = FixtureAgents()
        factory = Factory(Repository(self.repo_root), agents, recipe())
        run_id = factory.new_run()
        code, stdout, stderr = self.stage(factory, run_id, "analyze")
        self.assertEqual(code, 1, (stdout, stderr))
        self.assertEqual(agents.calls, [])
        _, status, error = self.cli(factory, "status", "--run", run_id)
        for output in (stdout, stderr, status, error):
            self.assertNotIn("ghp_" + "A" * 35, output)
            self.assertNotIn("synthetic sensitive fixture", output)

    def test_unmatched_pattern_is_not_silently_ignored(self):
        factory, agents, run_id = self.prepare(
            self.files(1), "Update `docs/knowledge/file_00.md` and `missing/**/*.py`."
        )
        before = len(agents.calls)
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        self.assertEqual(code, 1, (stdout, stderr))
        diagnostic = json.loads(stderr)["scope_diagnostic"]
        self.assertEqual(diagnostic["reason_code"], "no_match")
        self.assertEqual(len(agents.calls), before)

    def test_utf8_and_json_escaping_count_toward_source_context_limit(self):
        files = {
            f"docs/knowledge/file_{i:02}.md": ("界" * 11_000 + '\\\"' * 200) + "\n"
            for i in range(8)
        }
        factory, agents, run_id = self.prepare(files, "Update all files under `docs/knowledge/`.")
        before = len(agents.calls)
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        self.assertEqual(code, 1, (stdout, stderr))
        diagnostic = json.loads(stderr)["scope_diagnostic"]
        self.assertEqual(diagnostic["reason_code"], "context_limit")
        self.assertGreater(diagnostic["omitted_count"], 0)
        self.assertEqual(len(agents.calls), before)

    def test_json_escaping_counts_even_when_raw_contents_fit(self):
        files = {f"docs/knowledge/file_{i:02}.md": '"' * 16_000 for i in range(8)}
        self.assertLess(sum(len(text.encode("utf-8")) for text in files.values()), 256_000)
        factory, agents, run_id = self.prepare(files, "Update all files under `docs/knowledge/`.")
        before = len(agents.calls)
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        self.assertEqual(code, 1, (stdout, stderr))
        diagnostic = json.loads(stderr)["scope_diagnostic"]
        self.assertEqual(diagnostic["reason_code"], "context_limit")
        self.assertGreater(diagnostic["omitted_count"], 0)
        self.assertEqual(len(agents.calls), before)

    def test_moved_head_does_not_change_declared_scope(self):
        factory, agents, run_id = self.prepare(
            self.files(2), "Update all files under `docs/knowledge/`."
        )
        self.write("docs/knowledge/file_00.md", "NEW_HEAD_ONLY\n")
        self.write("docs/knowledge/extra.md", "NEW_HEAD_ONLY\n")
        self.commit()
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        self.assertEqual(code, 0, (stdout, stderr))
        call = next(c for c in agents.calls if c["stage"] == "requirements" and c["role"] == "worker")
        self.assertEqual([item["path"] for item in call["data"]["source_files"]], sorted(self.files(2)))
        self.assertNotIn("NEW_HEAD_ONLY", json.dumps(call["data"]))

    def test_unrelated_urls_and_prose_do_not_declare_paths(self):
        factory, agents, run_id = self.prepare(
            self.files(1),
            "Update v1.2.3 and create `src/new.py`. See https://example.invalid/docs/ for background.\n"
            "Do not modify `missing/` or `src/**/*.py`.\n"
            "Explain how a/b works."
        )
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        self.assertEqual(code, 0, (stdout, stderr))
        self.assertTrue(any(c["stage"] == "requirements" and c["role"] == "worker" for c in agents.calls))

    def test_invalid_relative_glob_stops_before_requirements(self):
        factory, agents, run_id = self.prepare(
            self.files(1), "Update all files under `../outside/`."
        )
        before = len(agents.calls)
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        self.assertEqual(code, 1, (stdout, stderr))
        self.assertEqual(json.loads(stderr)["scope_diagnostic"]["reason_code"], "invalid_declaration")
        self.assertEqual(len(agents.calls), before)

    def test_required_business_sources_share_the_eight_file_limit(self):
        files = self.files(8)
        files["policy.md"] = "Synthetic policy.\n"
        factory, agents, run_id = self.prepare(files, "Update all files under `docs/knowledge/`.")
        state = factory.store.load(run_id)
        issue_context = workflow._issue_context(state["issue"])
        # The same projection used for typed business-rule origin/dependency paths.
        bundle = {"plans": [{"binding": {"origin": {"path": "policy.md"}, "dependency_paths": []}}]}
        before = len(agents.calls)
        with self.assertRaises(workflow.IssueScopeIncompleteError) as raised:
            factory._issue_source_context(run_id, state, issue_context, bundle)
        self.assertEqual(raised.exception.scope_diagnostic["reason_code"], "context_limit")
        self.assertEqual(raised.exception.scope_diagnostic["omitted_count"], 1)
        self.assertEqual(len(agents.calls), before)

    def test_scope_cannot_expand_self_host_grant(self):
        from factory import self_host

        factory, agents, run_id = self.prepare(
            {"README.md": "Allowed.\n", **self.files(2)}, "Update all files under `docs/knowledge/`."
        )
        repo = factory.repo
        issue = factory.store.load(run_id)["issue"]
        scoped_recipe = recipe()
        scoped_recipe["image"] = "sha256:" + "a" * 64
        grant_path = self.root / "grant.json"
        grant_path.write_text(json.dumps({
            "schema_version": 1,
            "repo_root": str(repo.root),
            "git_common_dir": str(repo.common_dir),
            "base_revision": repo.revision,
            "issue": "example/project#7",
            "issue_sha256": self_host.issue_digest(issue, repo.revision),
            "paths": ["README.md"],
            "runner_sha256": self_host.runner_sha256(),
            "recipe_sha256": self_host.recipe_digest(scoped_recipe),
            "image_id": scoped_recipe["image"],
        }), encoding="utf-8")
        grant_path.chmod(0o600)
        grant = self_host.load_grant(grant_path, repo)
        scoped = Factory(repo, agents, scoped_recipe, self_host=grant)
        scoped_run = scoped.new_run()
        scoped.run_stage(scoped_run, "analyze")
        scoped.run_stage(scoped_run, "graph")
        scoped.bind_issue(scoped_run, "example/project#7", self.root / "issue.json")
        scoped.triage_issue_intake(scoped_run)
        before = len(agents.calls)
        code, stdout, stderr = self.stage(scoped, scoped_run, "requirements")
        self.assertEqual(code, 1, (stdout, stderr))
        diagnostic = json.loads(stderr)["scope_diagnostic"]
        self.assertEqual(diagnostic["reason_code"], "grant_boundary")
        self.assertEqual(diagnostic["omitted_count"], 2)
        self.assertEqual(len(agents.calls), before)

    def test_self_host_grant_allows_nine_and_twelve_exact_paths(self):
        from factory import self_host

        paths = [
            "docs/acceptance.md", "docs/business-rules.md", "docs/codekb.md",
            "docs/acceptance-evidence.md", "docs/compatibility.md", "docs/entry-points.md",
            "docs/traceability.md", "docs/delivery.md", "docs/evidence-learning.md",
            "docs/issue-intake.md", "docs/software-factory-definition.md", "docs/operator-tools.md",
            "docs/packaging.md",
        ]
        for count in (9, 12):
            with self.subTest(count=count):
                factory, agents, _ = self.prepare(
                    {path: f"Fixture {index}\n" for index, path in enumerate(paths[:count])},
                    "Update all files under `docs/`.",
                )
                repo = factory.repo
                issue = {"number": 7, "title": "Update documentation",
                         "body": "Update all files under `docs/`.",
                         "state": "OPEN", "url": "https://github.com/example/project/issues/7",
                         "repository": "example/project"}
                scoped_recipe = recipe()
                scoped_recipe["image"] = "sha256:" + "a" * 64
                grant_path = self.root / "grant.json"
                grant_path.write_text(json.dumps({
                    "schema_version": 1, "repo_root": str(repo.root),
                    "git_common_dir": str(repo.common_dir), "base_revision": repo.revision,
                    "issue": "example/project#7", "issue_sha256": self_host.issue_digest(issue, repo.revision),
                    "paths": paths[:count], "runner_sha256": self_host.runner_sha256(),
                    "recipe_sha256": self_host.recipe_digest(scoped_recipe),
                    "image_id": scoped_recipe["image"],
                }), encoding="utf-8")
                grant_path.chmod(0o600)
                grant = self_host.load_grant(grant_path, repo)
                agents.scoped_source_path = paths[0]
                scoped = Factory(repo, agents, scoped_recipe, self_host=grant)
                run_id = scoped.new_run()
                scoped.run_stage(run_id, "analyze")
                scoped.run_stage(run_id, "graph")
                scoped.bind_issue(run_id, "example/project#7", self.root / "issue.json")
                scoped.triage_issue_intake(run_id)
                for stage in ("requirements", "spec", "implement"):
                    code, stdout, stderr = self.stage(scoped, run_id, stage)
                    self.assertEqual(code, 0, (stdout, stderr))
                for stage, role, key in (
                    ("requirements", "worker", "source_files"),
                    ("requirements", "reviewer", "pinned_source_files"),
                    ("implement", "worker", "source_files"),
                    ("implement", "reviewer", "pinned_source_files"),
                ):
                    call = next(c for c in agents.calls if c["stage"] == stage and c["role"] == role)
                    data = call["data"] if role == "worker" else call["data"]["prerequisites"]
                    self.assertEqual([item["path"] for item in data[key]], sorted(paths[:count]))
                    self.assertTrue(all(isinstance(item["content"], str) for item in data[key]))
                grant_path.write_text(json.dumps({**json.loads(grant_path.read_text()),
                                                  "paths": paths}), encoding="utf-8")
                with self.assertRaises(self_host.SelfHostError):
                    self_host.load_grant(grant_path, repo)

    def test_qualifiers_cannot_cross_approval_gaps_or_hide_selected_paths(self):
        cases = (
            ("## Out of scope\n", "gap\n", "Update `docs/knowledge/`."),
            ("Do not modify ", "", "`docs/knowledge/`."),
            ("See ", "", "`docs/knowledge/`."),
            ("", "", "`docs/knowledge/` is out of scope."),
            ("## Out of scope", " ignored", "\nUpdate `docs/knowledge/`."),
            ("`unclosed ", "", "docs/knowledge/"),
            ("[unclosed ", "", "`docs/knowledge/`"),
        )
        for prefix, gap, tail in cases:
            with self.subTest(prefix=prefix, gap=gap, tail=tail):
                body = prefix + gap + tail
                start = len(prefix + gap)
                ranges = [{"start": start, "end": len(body)}]
                if gap:
                    ranges.insert(0, {"start": 0, "end": len(prefix)})
                # Any qualifier outside the selected span cannot suppress it.
                if tail.endswith(" is out of scope."):
                    ranges[0]["end"] = start + len("`docs/knowledge/`")
                self.assertEqual(workflow._scope_declarations(
                    {"title": "Fixture", "body": body},
                    {"title": "Fixture", "body_included_ranges": ranges},
                ), ["docs/knowledge/"])

    def test_partial_negation_and_reference_cannot_hide_selected_declaration(self):
        for prefix, selected in (("Do not ", "exclude `docs/knowledge/`."),
                                 ("Do not ", "see `docs/knowledge/`."),
                                 ("", "`docs/knowledge/` is excluded")):
            with self.subTest(prefix=prefix, selected=selected):
                body = prefix + selected + (" not really." if not prefix else "")
                end = len(prefix + selected)
                self.assertEqual(workflow._scope_declarations(
                    {"title": "Fixture", "body": body},
                    {"title": "Fixture", "body_included_ranges": [{"start": len(prefix), "end": end}]},
                ), ["docs/knowledge/"])

    def test_scoped_selection_is_enforced_against_saved_intake(self):
        body = "## Out of scope\n" + "x" * 5000 + "\nUpdate all files under `docs/knowledge/`."
        start = body.index("Update")
        factory, agents, run_id = self.prepare(
            self.files(9), body, body_ranges=[(0, len("## Out of scope\n")), (start, len(body))]
        )
        before = len(agents.calls)
        code, stdout, stderr = self.stage(factory, run_id, "requirements", "--issue-body-range", f"{start}:{len(body)}")
        self.assertEqual(code, 1, (stdout, stderr))
        self.assertEqual(json.loads(stderr)["scope_diagnostic"]["reason_code"], "context_limit")
        self.assertEqual(len(agents.calls), before)

    def test_unselected_middle_heading_cannot_hide_selected_tail(self):
        heading = "## Out of scope\n"
        body = "x" * 4500 + "\n" + heading + "x" * 5000 + "\nUpdate all files under `docs/knowledge/`."
        start = body.index("Update")
        factory, agents, run_id = self.prepare(
            self.files(9), body, body_ranges=[(start, len(body))]
        )
        selected = workflow._issue_context(factory.store.load(run_id)["issue"],
                                           factory._issue_intake_context(run_id, factory.store.load(run_id)["issue"]))
        self.assertEqual(selected["body_included_ranges"],
                         [{"start": 0, "end": 4000}, {"start": start, "end": len(body)}])
        before = len(agents.calls)
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        self.assertEqual(code, 1, (stdout, stderr))
        self.assertEqual(json.loads(stderr)["scope_diagnostic"]["reason_code"], "context_limit")
        self.assertEqual(json.loads(stderr)["scope_diagnostic"]["matched_count"], 9)
        self.assertEqual(len(agents.calls), before)

    def test_large_single_required_file_reaches_worker_and_reviewer_before_optional_metadata(self):
        path = "docs/knowledge/file_00.md"
        content = "x" * 255_000
        files = {path: content}
        files.update({f"noise/{'n' * 160}_{i}.txt": "optional" for i in range(7)})
        factory, agents, run_id = self.prepare(files, "Update all files under `docs/knowledge/`.")
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        self.assertEqual(code, 0, (stdout, stderr))
        worker = next(c for c in agents.calls if c["stage"] == "requirements" and c["role"] == "worker")
        reviewer = next(c for c in agents.calls if c["stage"] == "requirements" and c["role"] == "reviewer")
        sources = worker["data"]["source_files"]
        self.assertEqual(sources, reviewer["data"]["prerequisites"]["pinned_source_files"])
        self.assertEqual(next(item["content"] for item in sources if item["path"] == path), content)
        self.assertLessEqual(len(workflow._json_text(sources).encode("utf-8")), 256_000)

    def test_required_union_measured_before_optional_metadata_at_exact_json_limit(self):
        for extra in (0, 1):
            with self.subTest(extra=extra):
                paths = ["docs/knowledge/file_00.md", "policy.md"]
                records = [
                    {"path": paths[0], "blob": "a" * 40, "size": 1, "content": "x"},
                    {"path": paths[1], "blob": "b" * 40, "size": 255_000, "content": "y" * 255_000},
                ]
                size = 255_000
                for _ in range(5):
                    records[1].update(size=size, content="y" * size)
                    measured = len(workflow._json_text(records).encode("utf-8"))
                    size += 256_000 + extra - measured
                files = {paths[0]: "x", paths[1]: "y" * size}
                files.update({f"noise/file_{i}.txt": "optional" for i in range(8)})
                factory, agents, run_id = self.prepare(files, "Update `docs/knowledge/`.")
                state = factory.store.load(run_id)
                bundle = {"plans": [{"binding": {"origin": {"path": "policy.md"}, "dependency_paths": []}}]}
                context = workflow._source_context(
                    factory.repo, state["revision"], state["stages"]["analyze"]["artifact"],
                    {"title": "Fixture", "body": ""}, preferred_paths=paths, required_paths=paths,
                )
                supplied = {item["path"]: item for item in context if isinstance(item.get("content"), str)}
                if extra == 0:
                    self.assertEqual(set(supplied), set(paths))
                    self.assertEqual(len(workflow._json_text(context).encode("utf-8")), 256_000)
                    actual = factory._issue_source_context(run_id, state, workflow._issue_context(state["issue"]), bundle)
                    self.assertEqual({item["path"] for item in actual if isinstance(item.get("content"), str)}, set(paths))
                else:
                    self.assertLess(len(supplied), 2)
                    with self.assertRaises(workflow.WorkflowError):
                        factory._issue_source_context(run_id, state, workflow._issue_context(state["issue"]), bundle)

    def test_legacy_run_cannot_start_implementation_with_incomplete_scope(self):
        factory, agents, run_id = self.prepare(
            self.files(9), "Update all files under `docs/knowledge/`."
        )
        # Only the earlier stages simulate the pre-fix ranking behavior.
        with patch.object(workflow, "_issue_scope_paths", return_value=[]):
            for stage in ("requirements", "spec"):
                code, stdout, stderr = self.stage(factory, run_id, stage)
                self.assertEqual(code, 0, (stdout, stderr))
        before = len(agents.calls)
        code, stdout, stderr = self.stage(factory, run_id, "implement")
        self.assertEqual(code, 1, (stdout, stderr))
        self.assertEqual(json.loads(stderr)["reason_code"], "issue_scope_incomplete")
        self.assertEqual(len(agents.calls), before)

    def test_unselected_scope_declaration_stops_before_requirements(self):
        body = "Background.\n" + "x" * 13_000 + "\nUpdate all files under `docs/knowledge/`."
        factory, agents, run_id = self.prepare(self.files(2), body, body_ranges=[(4000, 6000)])
        before = len(agents.calls)
        code, stdout, stderr = self.stage(factory, run_id, "requirements", "--issue-body-range", "4000:6000")
        self.assertEqual(code, 1, (stdout, stderr))
        self.assertEqual(json.loads(stderr)["scope_diagnostic"]["reason_code"], "unselected_declaration")
        self.assertEqual(len(agents.calls), before)
        # A later stage invocation cannot replace the ranges bound by ADOPT.
        start = body.index("Update")
        code, stdout, stderr = self.stage(
            factory, run_id, "requirements", "--issue-body-range", f"{start}:{len(body)}"
        )
        self.assertEqual(code, 1, (stdout, stderr))
        self.assertEqual(json.loads(stderr)["scope_diagnostic"]["reason_code"], "unselected_declaration")
        self.assertEqual(len(agents.calls), before)

    def test_declaration_budget_counts_repeated_mentions(self):
        declaration = "`docs/knowledge/`"
        body = " ".join([declaration] * 32)
        issue = {"title": "Fixture", "body": body}
        context = {"title": "Fixture", "body_included_ranges": [{"start": 0, "end": len(body)}]}
        self.assertEqual(workflow._scope_declarations(issue, context), ["docs/knowledge/"])
        factory, agents, run_id = self.prepare(self.files(1), body + " " + declaration)
        before = len(agents.calls)
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        self.assertEqual(code, 1, (stdout, stderr))
        self.assertEqual(json.loads(stderr)["scope_diagnostic"]["reason_code"], "invalid_declaration")
        self.assertEqual(len(agents.calls), before)

    def test_excluded_headings_and_inline_mentions_have_different_budgets(self):
        heading_body = ("## Out of scope\n" + "`docs/old/`\n" * 33
                        + "## Scope\nUpdate `docs/knowledge/`.\n")
        factory, agents, run_id = self.prepare(self.files(1), heading_body)
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        self.assertEqual(code, 0, (stdout, stderr))
        self.assertTrue(any(call["stage"] == "requirements" for call in agents.calls))

        for prefix in ("Do not modify ", "See "):
            body = (prefix + "`docs/old/`.\n") * 33 + "Update `docs/knowledge/`.\n"
            with self.subTest(prefix=prefix):
                with self.assertRaises(workflow.IssueScopeIncompleteError) as raised:
                    workflow._scope_declarations({"title": "Fixture", "body": body}, {
                        "title": "Fixture", "body_included_ranges": [{"start": 0, "end": len(body)}],
                    })
                self.assertEqual(raised.exception.scope_diagnostic["reason_code"], "invalid_declaration")

        body = "Do not modify `docs/old/`.\n" * 33 + "Update `docs/knowledge/`.\n"
        files = self.files(1)
        files["docs/knowledge/file_00.md"] = "Revised synthetic fixture\n"
        factory, agents, run_id = self.prepare(files, body)
        before = len(agents.calls)
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        self.assertEqual(code, 1, (stdout, stderr))
        self.assertEqual(json.loads(stderr)["scope_diagnostic"]["reason_code"], "invalid_declaration")
        self.assertEqual(len(agents.calls), before)

    def test_maximum_body_with_unclosed_markdown_and_selected_tail(self):
        # A subprocess timeout bounds regressions in the parser on adversarial input.
        script = r'''
import json
from factory import workflow

prefix = "[docs/](https://example.invalid/docs/) https://example.invalid/src/ "
prefix = prefix.ljust(3999, "x") + "\n"
tail = "\nUpdate `docs/knowledge/`.\n"
results = []
for unit, hidden in (("[", True), ("[label](", True), (" ", False)):
    middle_end = "\nUpdate `docs/hidden/`." if hidden else ""
    size = 1_000_000 - len(prefix + middle_end + tail)
    padding = unit * (size // len(unit)) + unit[:size % len(unit)]
    body = prefix + padding + middle_end + tail
    assert len(body) == 1_000_000
    context = {"title": "Fixture", "body_included_ranges": [
        {"start": 0, "end": len(prefix)}, {"start": len(body) - len(tail), "end": len(body)}]}
    try:
        results.append(workflow._scope_declarations({"title": "Fixture", "body": body}, context))
    except workflow.IssueScopeIncompleteError as exc:
        results.append(exc.scope_diagnostic["reason_code"])
print(json.dumps(results))
'''
        env = {**os.environ, "PYTHONPATH": str(Path(workflow.__file__).resolve().parents[1])}
        result = subprocess.run([sys.executable, "-c", script], cwd=self.repo_root, env=env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout),
                         ["unselected_declaration", "unselected_declaration", ["docs/knowledge/"]])

    def test_scope_scanners_match_legacy_on_short_inputs(self):
        cases = (
            "", "`a/b/` and `unclosed", "``a.py`` `x` `a b/`", "日本語/資料/ 更新 docs/知識/",
            "é/ß.py e\u0301/x.py ²/Ⅳ/", "/a/b/ ../x.py .env a..b /a/.x",
            "src/**/*.py src/file?.py [a]/x.py foo[bar].txt", "[docs/](https://example.invalid/a/)",
            "[open](no closing `src/`", "[[a]x[b](target) `src/`", "[a](x)[b](y) src/",
            "https://example.invalid/a/ ssh://host/path/ git@host:repo/ `src/`",
            "[a] [b](x) [c]( [d] `docs/`", "a/b/\n`x.py`\n[open](x",
        )
        for text in cases:
            with self.subTest(text=text):
                # Keep the backtracking reference confined to tiny fixtures.
                self.assertLessEqual(len(text), 200)
                expected = [(m.start(), m.end(), m.lastgroup) for m in _LEGACY_SCOPE_TOKENS.finditer(text)]
                self.assertEqual(list(workflow._scope_tokens(text)), expected)
                self.assertEqual(workflow._mask_scope_tokens(text), _LEGACY_SCOPE_TOKENS.sub(" ", text))
                for line in text.splitlines(keepends=True):
                    masked = _LEGACY_SCOPE_LINKS.sub(lambda m: " " * len(m.group()), line)
                    self.assertEqual(workflow._mask_scope_links(line), masked)
                    urls_masked = _LEGACY_SCOPE_URLS.sub(lambda m: " " * len(m.group()), masked)
                    actual = workflow._SCOPE_URLS.sub(lambda m: " " * len(m.group()), workflow._mask_scope_links(line))
                    self.assertEqual(actual, urls_masked)

    def test_scope_exclusions_and_japanese_without_verb(self):
        cases = (
            ("Update all files under `docs/knowledge/`. Do not modify `docs/old/`.", ["docs/knowledge/"]),
            ("Update all files under `docs/knowledge/` except `docs/old/`.", ["docs/knowledge/"]),
            ("`docs/knowledge/` 全ファイル。 `docs/old/` は対象外。", ["docs/knowledge/"]),
            ("Update v1.2.3 and create `src/new.py`. See https://example.invalid/docs/.", []),
            ("Update all files under 日本語/資料/", ["日本語/資料/"]),
            ("更新 docs/知識/", ["docs/知識/"]),
            ("Update all files in `docs/knowledge/` (do not modify generated files).", ["docs/knowledge/"]),
            ("`docs/knowledge/` は除外しない。", ["docs/knowledge/"]),
            ("Do not exclude `docs/knowledge/`.", ["docs/knowledge/"]),
            ("Never exclude `docs/knowledge/`.", ["docs/knowledge/"]),
            ("Do not ever exclude `docs/knowledge/`.", ["docs/knowledge/"]),
            ("`docs/knowledge/` は対象外ではない。", ["docs/knowledge/"]),
            ("`docs/knowledge/` は対象外ではありません。", ["docs/knowledge/"]),
            ("`docs/knowledge/` は対象外とはしない。", ["docs/knowledge/"]),
            ("`docs/knowledge/` は対象外というわけではない。", ["docs/knowledge/"]),
            ("`docs/knowledge/` は対象外とする。", []),
            ("See `docs/reference/` for background. Update `src/**/*.py`.", ["src/**/*.py"]),
            ("Update `docs/knowledge/` and `docs/old/` is out of scope.", ["docs/knowledge/"]),
        )
        for body, expected in cases:
            with self.subTest(body=body):
                issue = {"title": "Fixture", "body": body}
                context = {"title": "Fixture", "body_included_ranges": [{"start": 0, "end": len(body)}]}
                self.assertEqual(workflow._scope_declarations(issue, context), expected)

    def test_scope_deletion_exclusion_does_not_hide_ninth_file(self):
        self.assert_negated_exclusion_stops_before_requirements(
            "`docs/knowledge/` is excluded from deletion but must be updated."
        )

    def test_scope_positive_contrast_does_not_hide_ninth_file(self):
        self.assert_negated_exclusion_stops_before_requirements(
            "Do not modify `docs/old/` and `docs/knowledge/` should be updated."
        )

    def test_scope_english_conditional_and_contrast_continuations(self):
        cases = (
            ("`docs/knowledge/` is excluded from scope, unless updated.", ["docs/knowledge/"]),
            ("`docs/knowledge/` is excluded unless updated.", ["docs/knowledge/"]),
            ("`docs/knowledge/` is excluded but must be updated.", ["docs/knowledge/"]),
            ("`docs/knowledge/` is out of scope for tests.", ["docs/knowledge/"]),
            ("If archived, `docs/knowledge/` is excluded.", ["docs/knowledge/"]),
            ("Do not modify `docs/knowledge/` unless requested.", ["docs/knowledge/"]),
            ("Do not modify `docs/old/` and `docs/knowledge/` should be updated.", ["docs/knowledge/"]),
            ("Do not modify `docs/old/` but `docs/knowledge/` should be updated.", ["docs/knowledge/"]),
            ("Do not modify `docs/old/` or `docs/knowledge/`.", []),
            ("If `migration` fails, `docs/knowledge/` is excluded.", ["docs/knowledge/"]),
            ("If CI/CD fails, `docs/knowledge/` is excluded.", ["docs/knowledge/"]),
            ("If " + "a long condition " * 30 + "fails, `docs/knowledge/` is excluded.", ["docs/knowledge/"]),
            ("Only if tests fail, `docs/knowledge/` is excluded.", ["docs/knowledge/"]),
            ("Only when tests fail, do not modify `docs/knowledge/`.", ["docs/knowledge/"]),
            ("If `a; b` fails, `docs/knowledge/` is excluded.", ["docs/knowledge/"]),
            ("If `a. b` fails, do not modify `docs/knowledge/`.", ["docs/knowledge/"]),
            ("Do not modify `docs/knowledge/` but it must be updated.", ["docs/knowledge/"]),
            ("Do not modify `docs/knowledge/` but update it.", ["docs/knowledge/"]),
            ("Do not modify `docs/old/` but update `docs/knowledge/`.", ["docs/knowledge/"]),
        )
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(workflow._scope_declarations(
                    {"title": "Fixture", "body": body},
                    {"title": "Fixture", "body_included_ranges": [{"start": 0, "end": len(body)}]},
                ), expected)

    def assert_qualified_exclusion_stops_before_requirements(self, body):
        factory, agents, run_id = self.prepare(self.files(9), body)
        before = len(agents.calls)
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        calls = agents.calls[before:]
        observed = [
            [item["path"] for item in call["data"].get("source_files", [])]
            for call in calls if call["stage"] == "requirements" and call["role"] == "worker"
        ]
        self.assertEqual(code, 1, f"exit={code}; worker_count={len(observed)}; files={observed}")
        failure = json.loads(stderr)
        self.assertEqual(failure["reason_code"], "issue_scope_incomplete")
        diagnostic = failure["scope_diagnostic"]
        self.assertEqual((diagnostic["reason_code"], diagnostic["matched_count"], diagnostic["omitted_count"]),
                         ("context_limit", 9, 1))
        self.assertEqual(calls, [])
        status_code, status, error = self.cli(factory, "status", "--run", run_id)
        self.assertEqual(status_code, 0, error)
        saved = json.loads(status)["status"]["stages"]["requirements"]
        self.assertEqual(saved["scope_diagnostic"], diagnostic)
        self.assertEqual(saved["history"][-1]["scope_diagnostic"], diagnostic)

    def test_list_conditional_does_not_hide_ninth_file(self):
        self.assert_qualified_exclusion_stops_before_requirements(
            "- If archived, `docs/knowledge/` is excluded."
        )

    def test_soft_break_conditional_does_not_hide_ninth_file(self):
        self.assert_qualified_exclusion_stops_before_requirements(
            "If archived,\n`docs/knowledge/` is excluded."
        )

    def test_japanese_parenthetical_does_not_hide_ninth_file(self):
        for body in (
            "`docs/knowledge/`は対象外（ただし更新する）。",
            "`docs/knowledge/` は対象外 (ただし更新する)。",
        ):
            with self.subTest(body=body):
                self.assert_qualified_exclusion_stops_before_requirements(body)

    def test_conditional_soft_break_boundaries_and_japanese_controls(self):
        cases = (
            ("If archived,\n`docs/knowledge/` is excluded. `docs/old/` is excluded.", ["docs/knowledge/"]),
            ("If archived,\n\n`docs/knowledge/` is excluded.", []),
            ("If archived,\n# Notes\n`docs/knowledge/` is excluded.", []),
            ("If archived,\n- `docs/knowledge/` is excluded.", []),
            ("- `docs/knowledge/` is excluded.", []),
            ("- Do not modify `docs/knowledge/`.", []),
            ("1. If archived, `docs/knowledge/` is excluded.", ["docs/knowledge/"]),
            ("2) If archived, `docs/knowledge/` is excluded.", ["docs/knowledge/"]),
            ("- If archived, `docs/knowledge/` is excluded.", ["docs/knowledge/"]),
            ("+ If archived, `docs/knowledge/` is excluded.", ["docs/knowledge/"]),
            ("- `docs/knowledge/file-*.md` and `docs/knowledge/file+*.md`", ["docs/knowledge/file-*.md", "docs/knowledge/file+*.md"]),
            ("`docs/knowledge/`は対象外。", []),
            ("`docs/old/` は対象外、ただし `docs/knowledge/` を更新する。", ["docs/knowledge/"]),
            ("`docs/knowledge/` は対象外（ただし更新する）。", ["docs/knowledge/"]),
            ("`docs/knowledge/` は対象外 (ただし更新する)。", ["docs/knowledge/"]),
            ("`docs/knowledge/` は対象外（ただし更新する。", ["docs/knowledge/"]),
            ("`docs/knowledge/` は対象外 (ただし更新する）。", ["docs/knowledge/"]),
            ("`docs/old/` は対象外（ただし `docs/knowledge/` を更新する）。", ["docs/knowledge/"]),
            ("`docs/old/` は対象外 (ただし `docs/knowledge/` を更新する)。", ["docs/knowledge/"]),
            ("`docs/knowledge/` は対象外（ただし `docs/knowledge/` を更新する）。", ["docs/knowledge/"]),
        )
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(workflow._scope_declarations(
                    {"title": "Fixture", "body": body},
                    {"title": "Fixture", "body_included_ranges": [{"start": 0, "end": len(body)}]},
                ), expected)
        body = "If archived,\n`docs/knowledge/` is excluded."
        split = body.index("`")
        self.assertEqual(workflow._scope_declarations(
            {"title": "Fixture", "body": body},
            {"title": "Fixture", "body_included_ranges": [{"start": split, "end": len(body)}]},
        ), [])

    def test_declared_tree_and_metadata_budget_failures_are_scoped(self):
        for failure, reason in (("tree", "unsafe_or_unavailable"), ("metadata", "context_limit")):
            with self.subTest(failure=failure):
                factory, agents, run_id = self.prepare(self.files(2), "Update `docs/knowledge/`.")
                original_context = workflow._source_context
                original_git = workflow.sources.git_run
                faults = 0

                def failing_git(root, *args, **kwargs):
                    nonlocal faults
                    if args[:2] == ("--literal-pathspecs", "ls-tree"):
                        faults += 1
                        raise workflow.sources.SourceError("PRIVATE_TREE_FAILURE")
                    return original_git(root, *args, **kwargs)

                def failing_context(*args, **kwargs):
                    nonlocal faults
                    if failure == "metadata":
                        faults += 1
                        return original_context(*args, **kwargs, max_bytes=1)
                    with patch.object(workflow.sources, "git_run", side_effect=failing_git):
                        return original_context(*args, **kwargs)

                before = len(agents.calls)
                with patch.object(workflow, "_source_context", side_effect=failing_context):
                    code, stdout, stderr = self.stage(factory, run_id, "requirements")
                self.assertEqual(faults, 1)
                self.assertEqual(code, 1, (stdout, stderr))
                failure_result = json.loads(stderr)
                status_code, status, error = self.cli(factory, "status", "--run", run_id)
                self.assertEqual(status_code, 0, error)
                status = json.loads(status)["status"]
                saved = status["stages"]["requirements"]
                self.assertEqual(failure_result.get("reason_code"), "issue_scope_incomplete",
                                 f"cli_reason={failure_result.get('reason_code')}; "
                                 f"saved_failure_class={saved.get('failure_class')}; "
                                 f"stop_guidance={status.get('stop_gate', {}).get('guidance_code')}")
                diagnostic = failure_result["scope_diagnostic"]
                self.assertEqual((diagnostic["reason_code"], diagnostic["matched_count"], diagnostic["omitted_count"]),
                                 (reason, 2, 2))
                self.assertEqual(saved["failure_class"], "issue_scope_incomplete")
                self.assertEqual(saved["scope_diagnostic"], diagnostic)
                self.assertEqual(saved["history"][-1]["scope_diagnostic"], diagnostic)
                self.assertEqual(status["stop_gate"]["guidance_code"], "issue_scope_incomplete")
                self.assertNotIn("PRIVATE_TREE_FAILURE", stderr + json.dumps(status))
                self.assertEqual(len(agents.calls), before)

    def test_optional_and_business_only_tree_and_budget_errors_keep_classification(self):
        for mode in ("optional", "business"):
            for failure in ("tree", "metadata"):
                with self.subTest(mode=mode, failure=failure):
                    path = "docs/knowledge/file_00.md"
                    factory, agents, run_id = self.prepare(
                        {path: f"Document {mode} {failure}\n"}, "Update documentation."
                    )
                    state = factory.store.load(run_id)
                    original_git = workflow.sources.git_run
                    original_context = workflow._source_context
                    faults = 0

                    def failing_git(root, *args, **kwargs):
                        nonlocal faults
                        if args[:2] == ("--literal-pathspecs", "ls-tree"):
                            faults += 1
                            raise workflow.sources.SourceError("PRIVATE_TREE_FAILURE")
                        return original_git(root, *args, **kwargs)

                    def failing_context(*args, **kwargs):
                        nonlocal faults
                        if failure == "metadata":
                            faults += 1
                            return original_context(*args, **kwargs, max_bytes=1)
                        with patch.object(workflow.sources, "git_run", side_effect=failing_git):
                            return original_context(*args, **kwargs)

                    with patch.object(workflow, "_source_context", side_effect=failing_context), patch.object(
                        factory, "_business_rule_source_paths", return_value=[path] if mode == "business" else []
                    ):
                        with self.assertRaises(workflow.WorkflowError) as raised:
                            factory._issue_source_context(run_id, state, workflow._issue_context(state["issue"]))
                    self.assertEqual(faults, 1)
                    self.assertNotIsInstance(raised.exception, workflow.IssueScopeIncompleteError)
                    self.assertNotIn("PRIVATE_TREE_FAILURE", str(raised.exception))

    def test_scope_english_unconditional_exclusion_controls(self):
        cases = (
            ("`docs/knowledge/` is excluded.", []),
            ("`docs/knowledge/` is excluded from scope.", []),
            ("`docs/knowledge/` is excluded from the scope.", []),
            ("`docs/knowledge/` is excluded from this scope.", []),
            ("`docs/knowledge/` is out of scope.", []),
            ("`docs/knowledge/` is not in scope.", []),
            ("Do not modify `docs/knowledge/`.", []),
            ("`docs/old/` is excluded, update `docs/knowledge/`.", ["docs/knowledge/"]),
            ("`docs/old/` is excluded but update `docs/knowledge/`.", ["docs/knowledge/"]),
            ("`docs/old/` is excluded but `docs/knowledge/` must be updated.", ["docs/knowledge/"]),
            ("If `a; b` fails, update `docs/knowledge/`. `docs/old/` is excluded.", ["docs/knowledge/"]),
        )
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(workflow._scope_declarations(
                    {"title": "Fixture", "body": body},
                    {"title": "Fixture", "body_included_ranges": [{"start": 0, "end": len(body)}]},
                ), expected)

    def test_japanese_same_path_contrast_does_not_hide_ninth_file(self):
        self.assert_negated_exclusion_stops_before_requirements(
            "`docs/knowledge/` は対象外、ただし更新する。"
        )

    def test_partial_exclusion_at_saved_prefix_does_not_hide_ninth_file(self):
        clause = "Do not modify `docs/knowledge/`"
        body = ("x" * (3999 - len(clause)) + "\n" + clause
                + " unless requested.\n" + "x" * 13_000 + "\nBackground.")
        tail_start = body.rindex("Background.")
        factory, agents, run_id = self.prepare(
            self.files(9), body, body_ranges=[(tail_start, len(body))]
        )
        state = factory.store.load(run_id)
        saved = factory._issue_intake_context(run_id, state["issue"])
        self.assertEqual(saved["body_included_ranges"], [
            {"start": 0, "end": 4000}, {"start": tail_start, "end": len(body)}
        ])
        self.assertTrue(body[4000:].startswith(" unless requested."))
        before = len(agents.calls)
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        self.assertEqual(code, 1, (stdout, stderr, len(agents.calls) - before))
        failure = json.loads(stderr)
        self.assertEqual(failure["reason_code"], "issue_scope_incomplete")
        self.assertEqual(failure["scope_diagnostic"]["reason_code"], "context_limit")
        self.assertEqual(failure["scope_diagnostic"]["matched_count"], 9)
        self.assertEqual(failure["scope_diagnostic"]["omitted_count"], 1)
        self.assertEqual(len(agents.calls), before)

    def test_japanese_distinct_path_contrast_and_complete_sentence_controls(self):
        cases = (
            ("`docs/old/` は対象外、ただし `docs/knowledge/` を更新する。", ["docs/knowledge/"]),
            ("`docs/old/` は対象外  、ただし `docs/knowledge/` を更新する。", ["docs/knowledge/"]),
            ("`docs/knowledge/` は対象外  、ただし更新する。", ["docs/knowledge/"]),
            ("`docs/old/` は対象外、`docs/knowledge/` を更新する。", ["docs/knowledge/"]),
            ("`docs/knowledge/` は対象外、ただし更新する。", ["docs/knowledge/"]),
            ("`docs/knowledge/` は対象外、更新する。", ["docs/knowledge/"]),
            ("`docs/knowledge/` は対象外、`docs/knowledge/` を更新する。", ["docs/knowledge/"]),
            ("`docs/knowledge/` は対象外。", []),
        )
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(workflow._scope_declarations(
                    {"title": "Fixture", "body": body},
                    {"title": "Fixture", "body_included_ranges": [{"start": 0, "end": len(body)}]},
                ), expected)
        body = "Do not modify `docs/knowledge/`. Unselected continuation."
        self.assertEqual(workflow._scope_declarations(
            {"title": "Fixture", "body": body},
            {"title": "Fixture", "body_included_ranges": [{"start": 0, "end": body.index(" Unselected")}]},
        ), [])

    def assert_negated_exclusion_stops_before_requirements(self, body):
        factory, agents, run_id = self.prepare(self.files(9), body)
        before = len(agents.calls)
        code, stdout, stderr = self.stage(factory, run_id, "requirements")
        self.assertEqual(code, 1, (stdout, stderr))
        failure = json.loads(stderr)
        self.assertEqual(failure["reason_code"], "issue_scope_incomplete")
        self.assertEqual(failure["scope_diagnostic"]["reason_code"], "context_limit")
        self.assertEqual(failure["scope_diagnostic"]["matched_count"], 9)
        self.assertEqual(failure["scope_diagnostic"]["omitted_count"], 1)
        self.assertEqual(len(agents.calls), before)

    def test_english_negated_exclusion_does_not_hide_ninth_file(self):
        self.assert_negated_exclusion_stops_before_requirements("Do not exclude `docs/knowledge/`.")

    def test_japanese_negated_exclusion_does_not_hide_ninth_file(self):
        self.assert_negated_exclusion_stops_before_requirements("`docs/knowledge/` は対象外ではない。")

    @patch("factory.cli.create_agents", new=lambda *args, **kwargs: None)
    def test_snapshot_preflight_then_declared_scope_refusal_on_same_run(self):
        files = self.files(9)
        for path, content in files.items():
            self.write(path, content)
        self.commit()
        fixture = self.root / "issue.json"
        fixture.write_text(json.dumps({
            "number": 7, "title": "Update documentation",
            "body": "Update all files under `docs/knowledge/`.", "state": "OPEN",
            "url": "https://github.com/example/project/issues/7",
            "repository": "example/project",
        }), encoding="utf-8")
        recipe_path = self.root / "recipe.json"
        recipe_path.write_text(json.dumps(recipe()), encoding="utf-8")
        agents = FixtureAgents()
        agents.scoped_source_path = "docs/knowledge/file_00.md"
        factory = Factory(Repository(self.repo_root), agents, recipe())
        options = ("--recipe", str(recipe_path), "--allow-model-data", "--agent-runtime", "codex")
        total_bytes = sum(len(text.encode("utf-8")) for text in files.values())
        limit_bytes = total_bytes - 1
        with patch.object(workflow.branch, "MAX_SNAPSHOT_TOTAL_BYTES", limit_bytes):
            code, stdout, stderr = self.cli(factory, "start", *options)
            self.assertEqual(code, 1, (stdout, stderr))
            refusal = json.loads(stderr)
            self.assertEqual(refusal["failure_class"], "snapshot_capacity_exceeded")
            self.assertEqual(refusal["snapshot_capacity"], {
                "total_bytes": total_bytes, "limit_bytes": limit_bytes,
                "total_files": 9, "limit_files": workflow.branch.MAX_SNAPSHOT_FILES,
            })
            run_id = refusal["run_id"]
            code, stdout, stderr = self.cli(factory, "status", "--run", run_id)
            self.assertEqual(code, 0, stderr)
            status = json.loads(stdout)["status"]
            self.assertEqual(status["snapshot_preflight"]["snapshot_capacity"], refusal["snapshot_capacity"])
            self.assertEqual(status["stages"]["analyze"]["attempts"], 0)
            self.assertEqual(agents.calls, [])

        code, stdout, stderr = self.cli(
            factory, "start", "--run", run_id, "--issue", "example/project#7",
            "--issue-fixture", str(fixture), "--through", "requirements", *options,
        )
        self.assertEqual(code, 1, (stdout, stderr))
        refusal = json.loads(stderr)
        self.assertEqual(refusal["reason_code"], "issue_scope_incomplete")
        diagnostic = refusal["scope_diagnostic"]
        self.assertEqual((diagnostic["reason_code"], diagnostic["matched_count"], diagnostic["omitted_count"]),
                         ("context_limit", 9, 1))
        self.assertFalse(any(call["stage"] == "requirements" for call in agents.calls))
        self.assertTrue(any(call["stage"] == "issue_triage" for call in agents.calls))
        code, stdout, stderr = self.cli(factory, "status", "--run", run_id)
        self.assertEqual(code, 0, stderr)
        status = json.loads(stdout)["status"]
        self.assertNotIn("snapshot_preflight", status)
        requirements = status["stages"]["requirements"]
        self.assertEqual(requirements["failure_class"], "issue_scope_incomplete")
        self.assertEqual(requirements["scope_diagnostic"], diagnostic)
        self.assertEqual(requirements["history"][-1]["scope_diagnostic"], diagnostic)
        self.assertNotIn("snapshot_capacity", requirements["history"][-1])


if __name__ == "__main__":
    unittest.main()
