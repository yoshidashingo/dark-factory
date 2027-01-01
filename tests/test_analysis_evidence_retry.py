"""Regression coverage for one bounded analysis-evidence review retry."""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable

from factory import cli, workflow
from factory.agents import AgentError, AgentTimeoutError
from factory.state import BlockedArtifactReplayError, StateError
from factory.workflow import Factory
from test_analysis_full_source import _make_repo, _scoped_factory


_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_RETRY_AUDIT_PREFIX = "evidence_retry_audit_json:"


class ScriptedReviewer:
    """A local fake that records each independent review request."""

    def __init__(self, script: Callable[[dict[str, Any], int], tuple[dict[str, Any], str]]):
        self.script = script
        self.calls: list[dict[str, Any]] = []
        self.sessions: list[str] = []
        self.assertion_errors: list[str] = []
        self.instructions: list[str] = []
        self.schemas: list[dict[str, Any]] = []

    def respond(self, stage, role, instructions, data, schema):
        if (stage, role) != ("analyze", "reviewer"):
            raise AssertionError(f"Unexpected {role} call for {stage}")
        captured = json.loads(json.dumps(data, ensure_ascii=False))
        self.calls.append(captured)
        self.instructions.append(instructions)
        self.schemas.append(json.loads(json.dumps(schema, ensure_ascii=False)))
        try:
            response, session_id = self.script(captured, len(self.calls))
        except AssertionError as exc:
            # Retry code may deliberately catch reviewer failures. Keep test
            # assertions observable outside that boundary as well.
            self.assertion_errors.append(str(exc))
            raise
        self.sessions.append(session_id)
        return response, {
            "session_id": session_id,
            "requested_model": "codex-default",
            "requested_effort": "max",
        }


def _review_response(
    verdict: str,
    reason_code: str,
    feedback_ids: list[str],
    evidence: str = "fixture reviewer evidence",
) -> dict[str, Any]:
    return {
        "verdict": verdict,
        "evidence": [evidence],
        "reason_code": reason_code,
        "feedback_ids": feedback_ids,
    }


def _catalog(data: dict[str, Any]) -> list[dict[str, Any]]:
    prerequisites = data.get("prerequisites")
    if not isinstance(prerequisites, dict):
        raise AssertionError("Analysis reviewer payload has no prerequisites")
    result = prerequisites.get("available_source_evidence")
    if not isinstance(result, list):
        raise AssertionError("Analysis reviewer payload has no evidence catalog")
    return result


class AnalysisEvidenceRetryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="factory-analysis-evidence-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def _normal_factory(
        self,
        name: str,
        files: dict[str, str | bytes],
        agent: ScriptedReviewer,
        *,
        issue_body: str = "synthetic analysis retry fixture",
    ) -> tuple[Factory, str, Any]:
        repo = _make_repo(self.root / name, files)
        factory = Factory(repo, agent)
        run_id = factory.new_run()
        factory.store.bind_issue(
            run_id,
            {
                "number": 72,
                "title": "opaque selector fixture",
                "body": issue_body,
                "state": "OPEN",
                "url": "https://github.com/example/project/issues/72",
                "repository": "example/project",
            },
        )
        return factory, run_id, repo

    def _scoped_factory(
        self,
        name: str,
        files: dict[str, str | bytes],
        grant_paths: tuple[str, ...],
        agent: ScriptedReviewer,
    ) -> tuple[Factory, str, Any, Any]:
        repo = _make_repo(self.root / f"{name}-repo", files)
        scaffold, grant = _scoped_factory(
            self.root / f"{name}-metadata", repo, grant_paths
        )
        factory = Factory(repo, agent, scaffold.recipe, self_host=grant)
        return factory, factory.new_run(), repo, grant

    def _stopped_follow_up(self, name, error):
        """The first review asks for evidence with a BLOCK, and the one that gets it is stopped."""
        def script(data, call):
            if call == 1:
                return _review_response("BLOCK", "insufficient_context", [_catalog(data)[0]["id"]]), "first"
            if call == 2:
                raise error
            answer = _review_response("PASS", "none", [])
            if "prior_block_obligation" in data:
                answer["prior_block_resolution"] = {
                    "reason_code": "other", "disposition": "resolved", "evidence": "checked", "feedback": []}
            return answer, "third"

        agent = ScriptedReviewer(script)
        factory, run_id, _repo = self._normal_factory(
            name, {f"file_{i:02d}.py": f"VALUE = {i}\n" + "# x\n" * 9000 for i in range(12)}, agent)
        with self.assertRaises((KeyboardInterrupt, AgentTimeoutError, StateError)):
            factory.run_stage(run_id, "analyze")
        self.assertEqual(len(agent.calls), 2)
        return factory, run_id, agent

    def test_an_interrupted_follow_up_review_keeps_the_block_that_asked_for_it(self):
        factory, run_id, agent = self._stopped_follow_up("interrupt", KeyboardInterrupt())
        factory.run_stage(run_id, "analyze")
        self.assertEqual(agent.calls[2].get("prior_block_obligation"), {"reason_code": "other", "feedback_ids": []})

    def test_a_follow_up_review_that_times_out_keeps_the_block_that_asked_for_it(self):
        factory, run_id, agent = self._stopped_follow_up("timeout", AgentTimeoutError("review timed out"))
        with self.assertRaises(BlockedArtifactReplayError):
            factory.run_stage(run_id, "analyze")
        self.assertEqual(len(agent.calls), 2)

    def _assert_catalog_is_bounded_and_opaque(
        self, catalog: list[dict[str, Any]]
    ) -> None:
        self.assertLessEqual(len(catalog), 32)
        for item in catalog:
            self.assertIsInstance(item, dict)
            self.assertIsInstance(item.get("id"), str)
            self.assertRegex(item["id"], _ID_RE)
            self.assertIsInstance(item.get("path"), str)
            self.assertNotEqual(item["id"], item["path"])
            self.assertNotIn("/", item["id"])
            self.assertNotIn("\\", item["id"])
            self.assertNotIn("content", item)

    def _assert_one_final_attempt(self, state: dict[str, Any], status: str) -> None:
        stage = state["stages"]["analyze"]
        self.assertEqual(stage["status"], status)
        self.assertEqual(stage["attempts"], 1)
        self.assertEqual(len(stage["history"]), 1)

    def test_analysis_review_prompt_separates_full_blob_metadata_and_scope(self):
        """A long pinned file is visible whole; excerpt metadata is not source evidence."""

        prefix = "<!doctype html>\n<html><body>PINNED_HTML_START\n"
        suffix = "\nPINNED_HTML_END</body></html>\n"
        long_html = prefix + "x" * (93 * 1_024 - len(prefix) - len(suffix)) + suffix
        files = {
            "public/index.html": long_html,
            "README.md": "# Short pinned note\nvisible line\n",
        }

        def inspect_request(data: dict[str, Any], call: int):
            self.assertEqual(call, 1)
            context = data["prerequisites"]["pinned_source_files"]
            by_path = {item["path"]: item for item in context}
            self.assertEqual(by_path["public/index.html"]["content"], long_html)
            self.assertIn("PINNED_HTML_END", by_path["public/index.html"]["content"])
            self.assertEqual(by_path["README.md"]["content"], files["README.md"])
            inventory = {
                item["path"]: item for item in data["artifact"]["file_inventory"]["items"]
            }
            self.assertEqual(
                inventory["public/index.html"]["size"],
                len(long_html.encode("utf-8")),
            )
            self.assertEqual(
                inventory["public/index.html"]["blob"],
                by_path["public/index.html"]["blob"],
            )
            details = {
                item["path"]: item for item in data["artifact"]["file_details"]["items"]
            }
            self.assertEqual(details["public/index.html"]["excerpt"], "")
            return data

        def pass_script(data: dict[str, Any], call: int):
            inspect_request(data, call)
            return _review_response("PASS", "none", []), "full-html-pass-review-72"

        pass_agent = ScriptedReviewer(pass_script)
        repo = _make_repo(self.root / "review-boundary-repo", files)
        pass_factory = Factory(repo, pass_agent)
        pass_run = pass_factory.new_run()
        pass_result = pass_factory.run_stage(pass_run, "analyze")
        pass_state = pass_factory.store.load(pass_run)
        self.assertEqual(pass_result["revision"], pass_state["revision"])
        self.assertEqual(pass_state["stages"]["analyze"]["status"], "passed")
        self.assertTrue(
            all(item["passed"] for item in pass_state["reviews"]["analyze"]["checks"])
        )

        def block_script(data: dict[str, Any], call: int):
            inspect_request(data, call)
            return (
                _review_response(
                    "BLOCK",
                    "other",
                    [],
                    "The independent reviewer retained an unresolved blocker for this exact pinned artifact.",
                ),
                "full-html-block-review-72",
            )

        block_agent = ScriptedReviewer(block_script)
        block_factory = Factory(repo, block_agent)
        block_run = block_factory.new_run()
        with self.assertRaises(workflow.StateError):
            block_factory.run_stage(block_run, "analyze")
        blocked_state = block_factory.store.load(block_run)
        blocked_review = blocked_state["reviews"]["analyze"]
        self.assertEqual(blocked_state["revision"], pass_state["revision"])
        self.assertEqual(blocked_state["stages"]["analyze"]["status"], "blocked")
        self.assertEqual(blocked_review["reason_code"], "other")
        self.assertEqual(blocked_review["feedback_ids"], [])
        self.assertEqual(blocked_review["feedback_status"], "unidentified")
        self.assertNotEqual(pass_agent.sessions[0], block_agent.sessions[0])
        self.assertEqual(
            pass_agent.calls[0]["artifact"], block_agent.calls[0]["artifact"]
        )
        self.assertEqual(
            [item["passed"] for item in blocked_review["checks"]], [True, True]
        )

        # A second attempt on this exact run/artifact is rejected before another
        # independent review can erase the saved BLOCK.
        with self.assertRaises(workflow.StateError):
            block_factory.run_stage(block_run, "analyze")
        replay_state = block_factory.store.load(block_run)
        self.assertEqual(len(block_agent.calls), 1)
        self.assertEqual(replay_state["stages"]["analyze"]["status"], "failed")
        self.assertEqual(
            [item["status"] for item in replay_state["stages"]["analyze"]["history"]],
            ["blocked", "failed"],
        )
        self.assertEqual(
            replay_state["stages"]["analyze"]["history"][-1]["failure_class"],
            "blocked_artifact_replay",
        )

        instructions = pass_agent.instructions[0]
        self.assertIn("Issue-specific requirements and application quality are outside this stage", instructions)
        self.assertIn("ordinary omission or truncation metadata alone is not a contradiction", instructions)
        self.assertIn("BLOCK with insufficient_context", instructions)
        self.assertIn("exact current feedback_registry IDs", instructions)
        self.assertIn(
            "analysis_evidence_mismatch",
            pass_agent.schemas[0]["properties"]["reason_code"]["enum"],
        )

    def test_analysis_evidence_mismatch_is_stage_specific_and_survives_status_history(self):
        """An exact analysis contradiction code stays specific without triggering retrieval."""

        unissued_id = "not-issued-analysis-id"

        def script(data: dict[str, Any], call: int):
            self.assertEqual(call, 1)
            registry_ids = {item["id"] for item in data["feedback_registry"]}
            self.assertNotIn(unissued_id, registry_ids)
            return (
                _review_response(
                    "BLOCK", "analysis_evidence_mismatch", [unissued_id]
                ),
                "mismatch-review-72",
            )

        agent = ScriptedReviewer(script)
        factory, run_id, _repo = self._normal_factory(
            "analysis-mismatch",
            self._normal_files(count=9, size=20),
            agent,
        )
        with self.assertRaises(workflow.StateError):
            factory.run_stage(run_id, "analyze")

        state = factory.store.load(run_id)
        review = state["reviews"]["analyze"]
        stage = state["stages"]["analyze"]
        self.assertEqual(stage["status"], "blocked")
        self.assertEqual(review["reason_code"], "analysis_evidence_mismatch")
        self.assertEqual(review["feedback_ids"], [])
        self.assertEqual(review["reviewer_feedback_ids"], [])
        self.assertEqual(review["feedback_status"], "unidentified")
        self.assertEqual(stage["history"][0]["reason_code"], "analysis_evidence_mismatch")
        self.assertNotIn("evidence_retry", review)
        self.assertEqual(len(agent.calls), 1)
        self.assertNotIn(unissued_id, json.dumps(state, ensure_ascii=False))

        public_status = factory.status(run_id)["stages"]["analyze"]
        self.assertEqual(public_status["review"]["reason_code"], "analysis_evidence_mismatch")
        self.assertEqual(
            public_status["history"][0]["reason_code"], "analysis_evidence_mismatch"
        )
        cli_status = cli._safe_status(factory.status(run_id))
        self.assertEqual(
            cli_status["stages"]["analyze"]["review"]["reason_code"],
            "analysis_evidence_mismatch",
        )
        self.assertIn(
            "Independent analysis review found a mismatch",
            cli_status["stop_gate"]["next_action"],
        )
        self.assertEqual(
            workflow._canonical_review_reason_code(
                "analyze", "analysis_evidence_mismatch"
            ),
            "analysis_evidence_mismatch",
        )
        self.assertEqual(
            workflow._canonical_review_reason_code(
                "requirements", "analysis_evidence_mismatch"
            ),
            workflow.OUT_OF_STAGE_REVIEW_REASON,
        )
        self.assertIsNone(workflow._canonical_review_reason_code("analyze", "made_up"))

        exact_id: list[str] = []

        def identified_script(data: dict[str, Any], call: int):
            self.assertEqual(call, 1)
            catalog = _catalog(data)
            self.assertTrue(catalog)
            exact_id[:] = [catalog[0]["id"]]
            registry_ids = {item["id"] for item in data["feedback_registry"]}
            self.assertIn(exact_id[0], registry_ids)
            return (
                _review_response(
                    "BLOCK", "analysis_evidence_mismatch", exact_id
                ),
                "identified-mismatch-review-72",
            )

        identified_agent = ScriptedReviewer(identified_script)
        identified_factory, identified_run, _repo = self._normal_factory(
            "identified-analysis-mismatch",
            self._normal_files(count=9, size=20),
            identified_agent,
        )
        with self.assertRaises(workflow.StateError):
            identified_factory.run_stage(identified_run, "analyze")
        identified_state = identified_factory.store.load(identified_run)
        identified_review = identified_state["reviews"]["analyze"]
        self.assertEqual(identified_review["reason_code"], "analysis_evidence_mismatch")
        self.assertEqual(identified_review["feedback_ids"], exact_id)
        self.assertEqual(identified_review["feedback_status"], "identified")
        identified_cli_status = cli._safe_status(identified_factory.status(identified_run))
        self.assertIn(
            "pinned",
            identified_cli_status["stop_gate"]["next_action"].lower(),
        )
        self.assertNotIn(
            "Inspect the bounded review reason",
            identified_cli_status["stop_gate"]["next_action"],
        )

    def test_pass_feedback_ids_are_rejected(self):
        """A reason-code addition does not permit feedback IDs on PASS."""

        def pass_with_id_script(data: dict[str, Any], call: int):
            registry = {item["id"] for item in data["feedback_registry"]}
            identifier = next(iter(registry))
            return _review_response("PASS", "none", [identifier]), "pass-id-review-72"

        pass_agent = ScriptedReviewer(pass_with_id_script)
        pass_factory, pass_run, _repo = self._normal_factory(
            "pass-feedback-id", self._normal_files(count=9, size=20), pass_agent
        )
        with self.assertRaises(workflow.StateError):
            pass_factory.run_stage(pass_run, "analyze")
        pass_state = pass_factory.store.load(pass_run)
        self.assertNotEqual(pass_state["stages"]["analyze"]["status"], "passed")
        self.assertNotIn("analyze", pass_state["reviews"])

    def _normal_files(self, count: int = 10, size: int = 29_000) -> dict[str, str]:
        result: dict[str, str] = {}
        for index in range(count):
            path = f"file-{index:02}.txt"
            result[path] = f"PINNED:{path}\n" + "x" * size
        return result

    def _assert_retry_payload(
        self,
        agent: ScriptedReviewer,
        expected: dict[str, str],
        requested: dict[str, Any],
    ) -> None:
        self.assertEqual(len(agent.calls), 2)
        first, second = agent.calls
        self.assertEqual(first["artifact"], second["artifact"])

        requested_path = requested["path"]
        first_files = first["prerequisites"]["pinned_source_files"]
        first_by_path = {item["path"]: item for item in first_files}
        self.assertNotIn(requested_path, first_by_path)
        second_prerequisites = second["prerequisites"]
        second_files = second_prerequisites["pinned_source_files"]
        second_by_path = {item["path"]: item for item in second_files}
        self.assertIn(requested_path, second_by_path)
        self.assertEqual(second_by_path[requested_path]["content"], expected[requested_path])
        self.assertEqual(second_by_path[requested_path]["blob"], requested["blob"])
        self.assertEqual(
            second_by_path[requested_path]["size"],
            len(expected[requested_path].encode("utf-8")),
        )
        self.assertNotIn("WORKTREE_CANARY_72", second_by_path[requested_path]["content"])
        self.assertEqual(
            len(second_files),
            min(len(second_files), workflow.MAX_CONTEXT_FILES),
        )
        self.assertLessEqual(
            sum(isinstance(item.get("content"), str) for item in second_files),
            workflow.MAX_CONTEXT_FILES,
        )
        self.assertLessEqual(
            len(workflow._json_text(second_files).encode("utf-8")),
            workflow.MAX_SOURCE_CONTEXT_JSON_BYTES,
        )

        displaced = second_prerequisites.get("displaced_source_files", [])
        self.assertIsInstance(displaced, list)
        old_full_paths = {
            item["path"]
            for item in first_files
            if isinstance(item.get("content"), str)
        }
        lost = {
            path
            for path in old_full_paths - {requested_path}
            if path not in second_by_path
            or second_by_path[path].get("content") is None
        }
        self.assertTrue(lost, "The requested evidence should displace a prior full file")
        for path in lost:
            row = next((item for item in displaced if item.get("path") == path), None)
            self.assertIsNotNone(row, f"Displaced path {path} is not identified")
            self.assertIsNone(row.get("content"))
            self.assertIsInstance(row.get("omission_reason"), str)
            self.assertTrue(row["omission_reason"])

    def _exercise_mixed_fit_retry(self, *, scoped: bool) -> None:
        """Include one requested blob and explicitly omit another that cannot fit."""

        if scoped:
            medium_path = "docs/delivery.md"
            small_path = "docs/self-host-migration.md"
            large_path = "docs/self-hosting.md"
            files = {
                medium_path: "MIXED_MEDIUM_PINNED_72\n" + "m" * 250_000,
                small_path: "MIXED_SMALL_PINNED_72\n" + "s" * 20_000,
                large_path: "MIXED_LARGE_PINNED_72\n" + "l" * 300_000,
                "ungranted.txt": "MIXED_UNGRANTED_SENTINEL_72\n",
            }
            expected_grant = (medium_path, small_path, large_path)
        else:
            files = self._normal_files(count=8, size=29_000)
            files["file-08-small.txt"] = "MIXED_SMALL_PINNED_72\n" + "s" * 100
            files["file-09-large.txt"] = "MIXED_LARGE_PINNED_72\n" + "l" * 300_000
            small_path, large_path = "file-08-small.txt", "file-09-large.txt"
            expected_grant = None

        small_id: list[str] = []
        large_id: list[str] = []
        large_blob: list[str] = []
        agent: ScriptedReviewer

        def script(data: dict[str, Any], call: int):
            prerequisites = data["prerequisites"]
            if call == 1:
                catalog = _catalog(data)
                self._assert_catalog_is_bounded_and_opaque(catalog)
                by_path = {item["path"]: item for item in catalog}
                self.assertEqual(set(by_path), {small_path, large_path})
                small_id[:] = [by_path[small_path]["id"]]
                large_id[:] = [by_path[large_path]["id"]]
                large_blob[:] = [by_path[large_path]["blob"]]
                self.assertNotEqual(small_id[0], large_id[0])
                return (
                    _review_response(
                        "BLOCK",
                        "insufficient_context",
                        [small_id[0], large_id[0]],
                    ),
                    f"mixed-fit-{scoped}-review-1",
                )

            self.assertEqual(call, 2)
            context = prerequisites["pinned_source_files"]
            self.assertLessEqual(len(context), workflow.MAX_CONTEXT_FILES)
            self.assertLessEqual(
                len(workflow._json_text(context).encode("utf-8")),
                workflow.MAX_SOURCE_CONTEXT_JSON_BYTES,
            )
            small = next(item for item in context if item["path"] == small_path)
            self.assertEqual(small["content"], files[small_path])
            omitted_rows = prerequisites["omitted_requested_source_files"]
            large = next(item for item in omitted_rows if item["path"] == large_path)
            self.assertIsNone(large["content"])
            self.assertEqual(
                large["omission_reason"],
                "requested_source_file_exceeds_serialized_context_byte_limit",
            )
            self.assertNotIn("id", large)
            self.assertEqual(large["size"], len(files[large_path].encode("utf-8")))
            self.assertEqual(large["blob"], large_blob[0])
            complete_source_context = {
                "pinned_source_files": context,
                "displaced_source_files": prerequisites.get("displaced_source_files", []),
                "omitted_requested_source_files": omitted_rows,
            }
            self.assertLessEqual(
                len(workflow._json_text(complete_source_context).encode("utf-8")),
                workflow.MAX_SOURCE_CONTEXT_JSON_BYTES,
            )
            serialized = json.dumps(data, ensure_ascii=False)
            self.assertNotIn("MIXED_LARGE_PINNED_72", serialized)
            self.assertNotIn("MIXED_UNGRANTED_SENTINEL_72", serialized)
            return (
                _review_response("PASS", "none", []),
                f"mixed-fit-{scoped}-review-2",
            )

        agent = ScriptedReviewer(script)
        if scoped:
            factory, run_id, _repo, _grant = self._scoped_factory(
                "mixed-fit-scoped", files, expected_grant, agent
            )
        else:
            factory, run_id, _repo = self._normal_factory(
                "mixed-fit-normal", files, agent
            )
        factory.run_stage(run_id, "analyze")
        state = factory.store.load(run_id)
        self._assert_one_final_attempt(state, "passed")
        self.assertEqual(len(agent.calls), 2)
        self.assertNotEqual(agent.sessions[0], agent.sessions[1])
        self.assertEqual(agent.assertion_errors, [])
        audit = state["reviews"]["analyze"]["evidence_retry"]
        self.assertEqual(audit["requested_ids"], [small_id[0], large_id[0]])
        self.assertEqual(audit["included_ids"], [small_id[0]])
        self.assertIn(large_id[0], audit["issued_ids"])
        self.assertEqual(audit["retry_status"], "reviewed")
        self.assertLessEqual(
            len(json.dumps(audit, ensure_ascii=False, separators=(",", ":")).encode("utf-8")),
            4_096,
        )


    def test_analysis_and_grant_scope(self):
        """Normal and scoped reviews retry only fixed, in-scope pinned blobs."""

        expected = self._normal_files()
        normal_requested: dict[str, Any] = {}
        normal_agent: ScriptedReviewer

        def normal_script(data: dict[str, Any], call: int):
            files = data["prerequisites"]["pinned_source_files"]
            if call == 1:
                catalog = _catalog(data)
                self._assert_catalog_is_bounded_and_opaque(catalog)
                self.assertEqual(len(files), workflow.MAX_CONTEXT_FILES)
                self.assertTrue(
                    all(
                        item.get("content") == expected[item["path"]]
                        for item in files
                    )
                )
                self.assertGreaterEqual(len(catalog), 2)
                self.assertTrue(
                    all(item["path"] not in {row["path"] for row in files} for item in catalog)
                )
                normal_requested.update(catalog[-1])
                self.assertIn(normal_requested["path"], expected)
                self.assertTrue(
                    re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", normal_requested["blob"])
                )
                # The reviewer mutates the worktree after asking for evidence.
                (normal_repo.root / normal_requested["path"]).write_text(
                    "WORKTREE_CANARY_72\n", encoding="utf-8"
                )
                return (
                    _review_response(
                        "BLOCK", "insufficient_context", [normal_requested["id"]]
                    ),
                    "normal-review-1",
                )
            self._assert_retry_payload(normal_agent, expected, normal_requested)
            return _review_response("PASS", "none", []), "normal-review-2"

        normal_agent = ScriptedReviewer(normal_script)
        normal_factory, normal_run, normal_repo = self._normal_factory(
            "normal", expected, normal_agent
        )
        normal_result = normal_factory.run_stage(normal_run, "analyze")
        normal_state = normal_factory.store.load(normal_run)
        self.assertEqual(normal_result["revision"], normal_state["revision"])
        self._assert_one_final_attempt(normal_state, "passed")
        self.assertEqual(len(normal_agent.calls), 2)
        self.assertNotEqual(normal_agent.sessions[0], normal_agent.sessions[1])
        self.assertEqual(normal_agent.assertion_errors, [])
        self.assertEqual(
            normal_state["stages"]["analyze"]["artifact"]["revision"],
            normal_state["revision"],
        )
        self.assertIn(
            normal_requested["id"],
            json.dumps(normal_state["reviews"]["analyze"], ensure_ascii=False),
        )

        allowed_00 = "docs/delivery.md"
        allowed_01 = "docs/self-hosting.md"
        approved_new = "docs/self-host-migration.md"
        scoped_files = {
            allowed_00: "GRANTED_00_PINNED\n" + "a" * 130_000,
            allowed_01: "GRANTED_01_PINNED\n" + "b" * 130_000,
            "ungranted-eligible.txt": "UNGRANTED_SOURCE_SENTINEL_72\n" + "u" * 200,
        }
        scoped_expected = {
            path: content
            for path, content in scoped_files.items()
            if path in {allowed_00, allowed_01}
        }
        scoped_requested: dict[str, Any] = {}
        scoped_agent: ScriptedReviewer

        def scoped_script(data: dict[str, Any], call: int):
            serialized = json.dumps(data, ensure_ascii=False)
            self.assertNotIn("UNGRANTED_SOURCE_SENTINEL_72", serialized)
            if call == 1:
                catalog = _catalog(data)
                self._assert_catalog_is_bounded_and_opaque(catalog)
                paths = {item["path"] for item in catalog}
                self.assertEqual(paths, {allowed_01})
                context = data["prerequisites"]["pinned_source_files"]
                by_path = {item["path"]: item for item in context}
                self.assertEqual(
                    set(by_path),
                    {allowed_00, allowed_01, approved_new},
                )
                self.assertEqual(by_path[allowed_00]["content"], scoped_expected[allowed_00])
                self.assertIsNone(by_path[allowed_01]["content"])
                self.assertEqual(
                    by_path[allowed_01]["omission_reason"],
                    "serialized_source_context_byte_limit",
                )
                self.assertEqual(by_path[approved_new]["blob"], None)
                self.assertEqual(by_path[approved_new]["content"], None)
                scoped_requested.update(catalog[0])
                self.assertNotIn(approved_new, paths)
                self.assertNotIn("ungranted-eligible.txt", paths)
                (scoped_repo.root / scoped_requested["path"]).write_text(
                    "WORKTREE_CANARY_72\n", encoding="utf-8"
                )
                return (
                    _review_response(
                        "BLOCK", "insufficient_context", [scoped_requested["id"]]
                    ),
                    "scoped-review-1",
                )
            self.assertEqual(data["artifact"], scoped_agent.calls[0]["artifact"])
            context = data["prerequisites"]["pinned_source_files"]
            by_path = {item["path"]: item for item in context}
            self.assertEqual(
                by_path[allowed_01]["content"],
                scoped_expected[allowed_01],
            )
            self.assertEqual(by_path[allowed_01]["blob"], scoped_requested["blob"])
            self.assertNotIn("WORKTREE_CANARY_72", by_path[allowed_01]["content"])
            self.assertNotIn("ungranted-eligible.txt", by_path)
            return _review_response("PASS", "none", []), "scoped-review-2"

        scoped_agent = ScriptedReviewer(scoped_script)
        scoped_factory, scoped_run, scoped_repo, grant = self._scoped_factory(
            "scoped",
            scoped_files,
            (allowed_00, allowed_01, approved_new),
            scoped_agent,
        )
        scoped_result = scoped_factory.run_stage(scoped_run, "analyze")
        scoped_state = scoped_factory.store.load(scoped_run)
        self.assertEqual(scoped_result["revision"], scoped_state["revision"])
        self._assert_one_final_attempt(scoped_state, "passed")
        self.assertEqual(len(scoped_agent.calls), 2)
        self.assertNotEqual(scoped_agent.sessions[0], scoped_agent.sessions[1])
        self.assertEqual(scoped_agent.assertion_errors, [])
        self.assertEqual(
            set(grant.record()["paths"]),
            {allowed_00, allowed_01, approved_new},
        )
        self.assertIn(
            scoped_requested["id"],
            json.dumps(scoped_state["reviews"]["analyze"], ensure_ascii=False),
        )

        self._exercise_mixed_fit_retry(scoped=False)
        self._exercise_mixed_fit_retry(scoped=True)

    def test_broken_evidence_request_is_recorded_but_retrieves_nothing(self):
        def script(data: dict[str, Any], call: int):
            response = _review_response(
                "BLOCK", "insufficient_context", [_catalog(data)[0]["id"]])
            response["evidence"] = response["evidence"] * (workflow.MAX_REQUIREMENTS + 1)
            return response, f"broken-request-{call}"

        agent = ScriptedReviewer(script)
        factory, run_id, _repo = self._normal_factory(
            "broken-request", self._normal_files(count=9, size=10), agent
        )
        with self.assertRaisesRegex(workflow.StateError, "blocked by review"):
            factory.run_stage(run_id, "analyze")
        review = factory.store.load(run_id)["reviews"]["analyze"]
        self.assertEqual(agent.assertion_errors, [])
        self.assertEqual(len(agent.calls), 1)
        self.assertEqual(review["reason_code"], "insufficient_context")
        self.assertEqual(review["feedback_ids"], [])
        self.assertNotIn("evidence_retry", review)

    def test_invalid_and_unsafe_ids_are_rejected(self):
        """Empty, repeated, unknown, mixed, path-like, and dangerous IDs never retry."""

        cases: tuple[tuple[str, Callable[[str, Path], list[str]]], ...]
        cases = (
            ("empty", lambda valid, marker: []),
            ("duplicate", lambda valid, marker: [valid, valid]),
            ("unknown", lambda valid, marker: ["unissued-evidence-72"]),
            ("mixed", lambda valid, marker: [valid, "unissued-evidence-72"]),
            ("mixed-unsafe-path", lambda valid, marker: [valid, f"../../{marker.name}"]),
            ("mixed-overlong", lambda valid, marker: [valid, "x" * 65]),
            ("already-sent-path", lambda valid, marker: ["file-00.txt"]),
            ("unsafe-path", lambda valid, marker: [f"../../{marker.name}"]),
            ("unsafe-url", lambda valid, marker: ["https://example.invalid"]),
            ("unsafe-command", lambda valid, marker: [f"$(touch {marker})"]),
        )
        for name, ids_for in cases:
            with self.subTest(identifier_case=name):
                marker = self.root / f"{name}-must-not-exist"
                requested_ids: list[str] = []
                agent: ScriptedReviewer

                def script(data: dict[str, Any], call: int):
                    catalog = _catalog(data)
                    self._assert_catalog_is_bounded_and_opaque(catalog)
                    self.assertTrue(catalog)
                    valid_id = catalog[0]["id"]
                    requested_ids[:] = ids_for(valid_id, marker)
                    return (
                        _review_response(
                            "BLOCK", "insufficient_context", requested_ids
                        ),
                        f"invalid-review-{name}-1",
                    )

                agent = ScriptedReviewer(script)
                factory, run_id, _repo = self._normal_factory(
                    f"invalid-{name}", self._normal_files(count=9, size=10), agent
                )
                try:
                    factory.run_stage(run_id, "analyze")
                except workflow.StateError:
                    pass
                state = factory.store.load(run_id)
                self.assertEqual(len(agent.calls), 1)
                self.assertEqual(agent.assertion_errors, [])
                self.assertEqual(state["stages"]["analyze"]["status"], "blocked")
                self.assertEqual(state["reviews"]["analyze"]["feedback_ids"], [])
                self.assertEqual(state["stages"]["analyze"]["attempts"], 1)
                self.assertEqual(len(state["stages"]["analyze"]["history"]), 1)
                self.assertFalse(marker.exists(), "Model IDs must never be executed as shell commands")

        # A committed but ungranted file is not an available evidence ID or path.
        oversized = "GRANTED_LARGE_BLOB\n" + "q" * 300_000
        scoped_allowed_path = "docs/self-hosting.md"
        scoped_agent: ScriptedReviewer

        def scoped_script(data: dict[str, Any], call: int):
            catalog = _catalog(data)
            self._assert_catalog_is_bounded_and_opaque(catalog)
            self.assertEqual({item["path"] for item in catalog}, {scoped_allowed_path})
            self.assertNotIn("ungranted.txt", {item["path"] for item in catalog})
            return (
                _review_response(
                    "BLOCK", "insufficient_context", ["ungranted.txt"]
                ),
                "out-of-scope-review-1",
            )

        scoped_agent = ScriptedReviewer(scoped_script)
        scoped_factory, scoped_run, _repo, _grant = self._scoped_factory(
            "out-of-scope",
            {scoped_allowed_path: oversized, "ungranted.txt": "UNGRANTED_72"},
            (scoped_allowed_path,),
            scoped_agent,
        )
        try:
            scoped_factory.run_stage(scoped_run, "analyze")
        except workflow.StateError:
            pass
        scoped_state = scoped_factory.store.load(scoped_run)
        self._assert_one_final_attempt(scoped_state, "blocked")
        self.assertEqual(len(scoped_agent.calls), 1)
        self.assertEqual(scoped_agent.assertion_errors, [])
        self.assertNotIn(
            "UNGRANTED_72",
            json.dumps(scoped_agent.calls[0], ensure_ascii=False),
        )

        # Even a large pinned tree exposes only a bounded set of choices.
        capped_agent: ScriptedReviewer

        def capped_script(data: dict[str, Any], call: int):
            catalog = _catalog(data)
            self._assert_catalog_is_bounded_and_opaque(catalog)
            self.assertEqual(len(catalog), 32)
            self.assertEqual(len({item["id"] for item in catalog}), len(catalog))
            return (
                _review_response("BLOCK", "insufficient_context", ["not-issued-72"]),
                "capped-catalog-review-1",
            )

        capped_agent = ScriptedReviewer(capped_script)
        many_files = {
            f"catalog-{index:02}.txt": "small pinned source\n"
            for index in range(45)
        }
        capped_factory, capped_run, _repo = self._normal_factory(
            "catalog-cap", many_files, capped_agent
        )
        try:
            capped_factory.run_stage(capped_run, "analyze")
        except workflow.StateError:
            pass
        capped_state = capped_factory.store.load(capped_run)
        self._assert_one_final_attempt(capped_state, "blocked")
        self.assertEqual(len(capped_agent.calls), 1)
        self.assertEqual(capped_agent.assertion_errors, [])

        # A valid requested ID still cannot trigger review when its single blob
        # is larger than the entire serialized evidence envelope.
        too_large_agent: ScriptedReviewer

        def too_large_script(data: dict[str, Any], call: int):
            catalog = _catalog(data)
            self._assert_catalog_is_bounded_and_opaque(catalog)
            self.assertEqual(len(catalog), 1)
            return (
                _review_response("BLOCK", "insufficient_context", [catalog[0]["id"]]),
                "too-large-review-1",
            )

        too_large_agent = ScriptedReviewer(too_large_script)
        too_large_path = "docs/self-hosting.md"
        too_large_factory, too_large_run, _repo, _grant = self._scoped_factory(
            "too-large",
            {
                too_large_path: "TOO_LARGE_PINNED\n"
                + "x" * (workflow.MAX_SOURCE_CONTEXT_JSON_BYTES + 500)
            },
            (too_large_path,),
            too_large_agent,
        )
        try:
            too_large_factory.run_stage(too_large_run, "analyze")
        except workflow.StateError:
            pass
        too_large_state = too_large_factory.store.load(too_large_run)
        self._assert_one_final_attempt(too_large_state, "blocked")
        self.assertEqual(len(too_large_agent.calls), 1)
        self.assertEqual(too_large_agent.assertion_errors, [])
        omitted = too_large_agent.calls[0]["prerequisites"]["pinned_source_files"]
        self.assertIsNone(omitted[0]["content"])
        self.assertEqual(
            omitted[0]["omission_reason"],
            "serialized_source_context_byte_limit",
        )

    def test_deterministic_block_stops_retry(self):
        """A failed path audit or another BLOCK reason vetoes an evidence retry."""

        scenarios = (
            ("deterministic", "insufficient_context", True),
            ("reviewer-other", "other", False),
        )
        for name, reason, invalid_path in scenarios:
            with self.subTest(veto=name):
                files: dict[str, str] = self._normal_files(count=10, size=50)
                if invalid_path:
                    files["zz-invalid?.txt"] = "WINDOWS_PATH_VIOLATION_72\n"
                agent: ScriptedReviewer

                def script(data: dict[str, Any], call: int):
                    catalog = _catalog(data)
                    self._assert_catalog_is_bounded_and_opaque(catalog)
                    self.assertTrue(catalog)
                    return (
                        _review_response(
                            "BLOCK", reason, [catalog[0]["id"]]
                        ),
                        f"veto-review-{name}-1",
                    )

                agent = ScriptedReviewer(script)
                factory, run_id, _repo = self._normal_factory(
                    f"veto-{name}", files, agent
                )
                try:
                    factory.run_stage(run_id, "analyze")
                except workflow.StateError:
                    pass
                state = factory.store.load(run_id)
                self._assert_one_final_attempt(state, "blocked")
                self.assertEqual(len(agent.calls), 1)
                self.assertEqual(agent.assertion_errors, [])
                review = state["reviews"]["analyze"]
                self.assertEqual(review["verdict"], "BLOCK")
                if invalid_path:
                    self.assertEqual(review["checks_verdict"], "BLOCK")
                    self.assertEqual(review["stop_source"], "both")
                else:
                    self.assertEqual(review["reason_code"], "other")

    def test_an_unread_followup_stops_the_run_and_keeps_the_block(self):
        for mode in ("unread", "timeout-unread", "block-in-used-session", "interrupt-unread", "failure", "interrupt"):
            with self.subTest(mode):
                first_id: list[str] = []

                def script(data: dict[str, Any], call: int):
                    if call == 1:
                        first_id[:] = [_catalog(data)[0]["id"]]
                        return _review_response("BLOCK", "insufficient_context", first_id), f"{mode}-1"
                    self.assertEqual(call, 2)
                    if mode == "block-in-used-session":
                        return _review_response("BLOCK", "other", []), f"{mode}-1"
                    error = (
                        KeyboardInterrupt() if mode.startswith("interrupt")
                        else AgentTimeoutError("fixed") if mode == "timeout-unread" else AgentError("fixed"))
                    error.unread_output = mode not in {"failure", "interrupt"}
                    raise error

                agent = ScriptedReviewer(script)
                factory, run_id, _repo = self._normal_factory(
                    f"unread-{mode}", self._normal_files(count=9, size=20), agent)
                interrupted = mode.startswith("interrupt")
                with self.assertRaises(KeyboardInterrupt if interrupted else StateError):
                    factory.run_stage(run_id, "analyze")
                state = factory.store.load(run_id)
                self._assert_one_final_attempt(state, "interrupted" if interrupted else "blocked")
                obligation = workflow._prior_block_obligation(state, "analyze")
                self.assertEqual(obligation, {
                    "reason_code": "other" if interrupted else "insufficient_context",
                    "feedback_ids": [] if interrupted else first_id})
                status = cli._safe_status(factory.status(run_id))
                entry = status["stages"]["analyze"]["history"][-1]
                unread = mode not in {"failure", "interrupt"}
                self.assertIs(entry.get("review_unread", False), unread)
                self.assertEqual(status["stop_gate"].get("guidance_code") == "review_unread", unread)
                if unread:
                    with self.assertRaisesRegex(StateError, "verdict is unknown"):
                        factory.run_stage(run_id, "analyze", retry_reason="independent_evidence_added")
                    self.assertEqual(len(agent.calls), 2)

    def test_retry_limit_is_one(self):
        """A second BLOCK, reviewer failure, or reused session never approves."""

        for mode in ("second-block", "second-failure", "reused-session"):
            with self.subTest(retry_outcome=mode):
                agent: ScriptedReviewer
                first_id: list[str] = []

                def script(data: dict[str, Any], call: int):
                    if call == 1:
                        catalog = _catalog(data)
                        self._assert_catalog_is_bounded_and_opaque(catalog)
                        self.assertTrue(catalog)
                        first_id[:] = [catalog[0]["id"]]
                        return (
                            _review_response("BLOCK", "insufficient_context", first_id),
                            f"limit-review-{mode}-1",
                        )
                    self.assertEqual(call, 2, "Automatic analysis review must stop after one retry")
                    if mode == "second-failure":
                        raise RuntimeError("synthetic second-review failure")
                    if mode == "reused-session":
                        return (
                            _review_response("PASS", "none", []),
                            f"limit-review-{mode}-1",
                        )
                    # Repeating a previously accepted ID is replay and cannot
                    # trigger another attempt or turn a BLOCK into approval.
                    return (
                        _review_response(
                            "BLOCK", "insufficient_context", first_id
                        ),
                        f"limit-review-{mode}-2",
                    )

                agent = ScriptedReviewer(script)
                factory, run_id, _repo = self._normal_factory(
                    f"limit-{mode}", self._normal_files(count=9, size=20), agent
                )
                try:
                    result = factory.run_stage(run_id, "analyze")
                except workflow.StateError:
                    result = None
                state = factory.store.load(run_id)
                self.assertEqual(len(agent.calls), 2)
                self.assertEqual(agent.assertion_errors, [])
                self.assertEqual(state["stages"]["analyze"]["status"], "blocked")
                self.assertEqual(state["stages"]["analyze"]["attempts"], 1)
                self.assertEqual(len(state["stages"]["analyze"]["history"]), 1)
                self.assertIsNone(result)
                review = state["reviews"]["analyze"]
                self.assertEqual(review["verdict"], "BLOCK")
                audit = review["evidence_retry"]
                self.assertEqual(audit["initial"]["verdict"], "BLOCK")
                self.assertEqual(audit["final"]["verdict"], "BLOCK")
                if mode == "second-failure":
                    self.assertEqual(audit["retry_status"], "review_failed")
                elif mode == "second-block":
                    self.assertEqual(audit["retry_status"], "reviewed")
                else:
                    self.assertEqual(audit["retry_status"], "review_failed")

        # Evidence IDs include the run-stage attempt. A previous blocked
        # attempt's ID cannot request another retry for the same saved run.
        prior_id: list[str] = []
        stale_agent: ScriptedReviewer

        def stale_script(data: dict[str, Any], call: int):
            if call == 1:
                catalog = _catalog(data)
                self._assert_catalog_is_bounded_and_opaque(catalog)
                prior_id[:] = [catalog[0]["id"]]
                return (
                    _review_response("BLOCK", "insufficient_context", prior_id),
                    "stale-review-1",
                )
            if call == 2:
                return (
                    _review_response("BLOCK", "insufficient_context", prior_id),
                    "stale-review-2",
                )
            if call == 3:
                catalog = _catalog(data)
                self._assert_catalog_is_bounded_and_opaque(catalog)
                self.assertNotIn(prior_id[0], {item["id"] for item in catalog})
                return (
                    _review_response("BLOCK", "insufficient_context", prior_id),
                    "stale-review-3",
                )
            raise AssertionError("A stale identifier caused another automatic retry")

        stale_agent = ScriptedReviewer(stale_script)
        stale_files = self._normal_files(count=9, size=20)
        stale_files["file-00.txt"] = "STALE_AUDIT_SOURCE_SENTINEL_72\n"
        stale_factory, stale_run, _repo = self._normal_factory(
            "stale-id",
            stale_files,
            stale_agent,
            issue_body="STALE_AUDIT_ISSUE_BODY_72",
        )

        try:
            stale_factory.run_stage(stale_run, "analyze")
        except workflow.StateError:
            pass
        before_manual_rerun = stale_factory.store.load(stale_run)
        self.assertEqual(before_manual_rerun["stages"]["analyze"]["status"], "blocked")
        self.assertEqual(before_manual_rerun["stages"]["analyze"]["attempts"], 1)
        old_projection = before_manual_rerun["reviews"]["analyze"]["evidence_retry"]
        self.assertEqual(old_projection["initial"]["verdict"], "BLOCK")
        self.assertEqual(old_projection["requested_ids"], prior_id)
        self.assertIn(prior_id[0], old_projection["issued_ids"])
        self.assertEqual(
            old_projection["initial"]["session_sha256"],
            hashlib.sha256(b"stale-review-1").hexdigest(),
        )
        old_projection_json = json.dumps(
            old_projection, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
        old_audit_entries = [
            item
            for record in before_manual_rerun["evidence"]
            if record.get("stage") == "analyze"
            for item in record.get("items", [])
            if isinstance(item, str) and item.startswith(_RETRY_AUDIT_PREFIX)
        ]
        self.assertEqual(len(old_audit_entries), 1)
        old_audit_item = old_audit_entries[0]
        self.assertEqual(old_audit_item, _RETRY_AUDIT_PREFIX + old_projection_json)
        self.assertEqual(
            json.loads(old_audit_item.removeprefix(_RETRY_AUDIT_PREFIX)),
            old_projection,
        )
        self.assertNotIn("stale-review-1", old_projection_json)
        for sentinel in (
            "STALE_AUDIT_SOURCE_SENTINEL_72",
            "STALE_AUDIT_ISSUE_BODY_72",
            "fixture reviewer evidence",
        ):
            self.assertNotIn(sentinel, old_projection_json)

        # Replaying the same blocked artifact is refused before another model
        # call. The append-only evidence ledger still retains the prior audit.
        try:
            stale_factory.run_stage(stale_run, "analyze")
        except workflow.StateError:
            pass
        stale_state = stale_factory.store.load(stale_run)
        self.assertEqual(len(stale_agent.calls), 2)
        self.assertEqual(stale_agent.assertion_errors, [])
        self.assertEqual(stale_state["stages"]["analyze"]["status"], "failed")
        self.assertEqual(stale_state["stages"]["analyze"]["attempts"], 2)
        self.assertEqual(len(stale_state["stages"]["analyze"]["history"]), 2)
        self.assertEqual(
            [item["status"] for item in stale_state["stages"]["analyze"]["history"]],
            ["blocked", "failed"],
        )
        self.assertEqual(
            stale_state["stages"]["analyze"]["history"][-1]["failure_class"],
            "blocked_artifact_replay",
        )
        self.assertNotIn("analyze", stale_state["reviews"])
        retained_audit_entries = [
            item
            for record in stale_state["evidence"]
            if record.get("stage") == "analyze"
            for item in record.get("items", [])
            if isinstance(item, str) and item.startswith(_RETRY_AUDIT_PREFIX)
        ]
        self.assertEqual(retained_audit_entries, [old_audit_item])

        # A successful initial review's session cannot be reused by a later
        # stage in the same run to create approval.
        class CrossStageReviewer:
            def __init__(self):
                self.calls: list[tuple[str, dict[str, Any]]] = []
                self.analysis_session = "first-analysis-review-session-72"

            def respond(self, stage, role, instructions, data, schema):
                if role != "reviewer":
                    raise AssertionError(f"Unexpected {role} call for {stage}")
                self.calls.append((stage, data))
                if stage == "analyze" and len(self.calls) == 1:
                    catalog = _catalog(data)
                    return _review_response(
                        "BLOCK", "insufficient_context", [catalog[0]["id"]]
                    ), {
                        "session_id": self.analysis_session,
                        "requested_model": "codex-default",
                        "requested_effort": "max",
                    }
                if stage == "analyze" and len(self.calls) == 2:
                    return _review_response("PASS", "none", []), {
                        "session_id": "second-analysis-review-session-72",
                        "requested_model": "codex-default",
                        "requested_effort": "max",
                    }
                if stage == "graph":
                    return _review_response("PASS", "none", []), {
                        # Reuse the initial BLOCK review's session after the
                        # retry passed. Its hash is available only in the retry audit.
                        "session_id": self.analysis_session,
                        "requested_model": "codex-default",
                        "requested_effort": "max",
                    }
                raise AssertionError("Unexpected extra review call")

        cross_stage_agent = CrossStageReviewer()
        cross_stage_factory, cross_stage_run, _repo = self._normal_factory(
            "cross-stage-session",
            self._normal_files(count=9, size=20),
            cross_stage_agent,  # type: ignore[arg-type]
        )
        cross_stage_factory.run_stage(cross_stage_run, "analyze")
        after_analysis = cross_stage_factory.store.load(cross_stage_run)
        self.assertEqual(after_analysis["stages"]["analyze"]["status"], "passed")
        self.assertEqual(
            after_analysis["reviews"]["analyze"]["evidence_retry"]["initial"]["verdict"],
            "BLOCK",
        )
        self.assertEqual(
            after_analysis["reviews"]["analyze"]["evidence_retry"]["final"]["verdict"],
            "PASS",
        )
        try:
            cross_stage_factory.run_stage(cross_stage_run, "graph")
        except workflow.StateError:
            pass
        cross_stage_state = cross_stage_factory.store.load(cross_stage_run)
        self.assertEqual(
            [stage for stage, _data in cross_stage_agent.calls],
            ["analyze", "analyze", "graph"],
        )
        self.assertEqual(cross_stage_state["stages"]["analyze"]["status"], "passed")
        self.assertEqual(cross_stage_state["stages"]["graph"]["status"], "failed")
        self.assertEqual(cross_stage_state["stages"]["graph"]["attempts"], 1)

        # A malformed follow-up still contributes only its valid session
        # digest to append-only evidence. Exact BLOCK replay stops before review.
        first_id: list[str] = []
        session_b = "malformed-follow-up-session-B-72"
        malformed_agent: ScriptedReviewer

        def malformed_followup_script(data: dict[str, Any], call: int):
            if call == 1:
                catalog = _catalog(data)
                self._assert_catalog_is_bounded_and_opaque(catalog)
                first_id[:] = [catalog[0]["id"]]
                return (
                    _review_response("BLOCK", "insufficient_context", first_id),
                    "malformed-initial-session-A-72",
                )
            if call == 2:
                return (
                    {
                        "verdict": "BLOCK",
                        "evidence": ["MALFORMED_FOLLOWUP_PROSE_SENTINEL_72"],
                        "reason_code": "insufficient_context",
                        "feedback_ids": [],
                        "unexpected_field": "INVALID_REVIEW_INPUT_SENTINEL_72",
                    },
                    session_b,
                )
            raise AssertionError("An identical blocked artifact reached another review")

        malformed_agent = ScriptedReviewer(malformed_followup_script)
        malformed_factory, malformed_run, _repo = self._normal_factory(
            "malformed-followup-session",
            self._normal_files(count=9, size=20),
            malformed_agent,
        )
        try:
            malformed_factory.run_stage(malformed_run, "analyze")
        except workflow.StateError:
            pass
        before_manual_reuse = malformed_factory.store.load(malformed_run)
        self.assertEqual(before_manual_reuse["stages"]["analyze"]["status"], "blocked")
        self.assertEqual(before_manual_reuse["stages"]["analyze"]["attempts"], 1)
        self.assertEqual(
            before_manual_reuse["reviews"]["analyze"]["evidence_retry"]["retry_status"],
            "review_failed",
        )
        session_b_digest = hashlib.sha256(session_b.encode("utf-8")).hexdigest()
        session_b_item = "prior_reviewer_session_sha256:" + session_b_digest
        before_items = [
            item
            for record in before_manual_reuse["evidence"]
            if record.get("stage") == "analyze"
            for item in record.get("items", [])
        ]
        self.assertIn(session_b_item, before_items)
        before_json = json.dumps(before_manual_reuse, ensure_ascii=False)
        self.assertNotIn(session_b, before_json)
        self.assertNotIn("MALFORMED_FOLLOWUP_PROSE_SENTINEL_72", before_json)
        self.assertNotIn("INVALID_REVIEW_INPUT_SENTINEL_72", before_json)

        try:
            malformed_factory.run_stage(malformed_run, "analyze")
        except workflow.StateError:
            pass
        malformed_state = malformed_factory.store.load(malformed_run)
        self.assertEqual(len(malformed_agent.calls), 2)
        self.assertEqual(malformed_agent.assertion_errors, [])
        self.assertEqual(malformed_state["stages"]["analyze"]["status"], "failed")
        self.assertEqual(malformed_state["stages"]["analyze"]["attempts"], 2)
        self.assertEqual(
            malformed_state["stages"]["analyze"]["history"][-1]["failure_class"],
            "blocked_artifact_replay",
        )
        self.assertNotIn("analyze", malformed_state["reviews"])
        final_evidence_items = [
            item
            for record in malformed_state["evidence"]
            if record.get("stage") == "analyze"
            for item in record.get("items", [])
        ]
        self.assertEqual(
            [item for item in final_evidence_items if item.startswith("prior_reviewer_session_sha256:")],
            [session_b_item],
        )
        self.assertEqual(
            [item for item in final_evidence_items if item.startswith(_RETRY_AUDIT_PREFIX)],
            [next(item for item in before_items if item.startswith(_RETRY_AUDIT_PREFIX))],
        )
        state_without_evidence = {
            key: value for key, value in malformed_state.items() if key != "evidence"
        }
        self.assertNotIn(session_b_digest, json.dumps(state_without_evidence, ensure_ascii=False))
        final_json = json.dumps(malformed_state, ensure_ascii=False)
        self.assertNotIn(session_b, final_json)
        self.assertNotIn("MALFORMED_FOLLOWUP_PROSE_SENTINEL_72", final_json)
        self.assertNotIn("INVALID_REVIEW_INPUT_SENTINEL_72", final_json)

    def test_initial_and_final_audit_are_bounded(self):
        """Persist reviewer verdict and digest metadata without input or prose."""

        expected = self._normal_files(count=9, size=40)
        requested: list[str] = []
        agent: ScriptedReviewer

        def script(data: dict[str, Any], call: int):
            if call == 1:
                catalog = _catalog(data)
                self._assert_catalog_is_bounded_and_opaque(catalog)
                requested[:] = [catalog[0]["id"]]
                return (
                    _review_response(
                        "BLOCK",
                        "insufficient_context",
                        requested,
                        "AUDIT_REVIEWER_PROSE_SENTINEL_72",
                    ),
                    "audit-review-1",
                )
            return (
                _review_response(
                    "PASS", "none", [], "AUDIT_FINAL_REVIEWER_PROSE_SENTINEL_72"
                ),
                "audit-review-2",
            )

        agent = ScriptedReviewer(script)
        factory, run_id, _repo = self._normal_factory(
            "audit",
            expected,
            agent,
            issue_body="AUDIT_ISSUE_BODY_SENTINEL_72",
        )
        factory.run_stage(run_id, "analyze")
        state = factory.store.load(run_id)
        self._assert_one_final_attempt(state, "passed")
        self.assertEqual(agent.assertion_errors, [])
        review = state["reviews"]["analyze"]
        audit = review.get("evidence_retry")
        self.assertIsInstance(audit, dict)
        self.assertEqual(
            set(audit),
            {
                "initial",
                "issued_ids",
                "requested_ids",
                "included_ids",
                "retry_status",
                "final",
            },
        )
        self.assertEqual(
            set(audit["initial"]),
            {"verdict", "reason_code", "session_sha256", "evidence_sha256"},
        )
        self.assertEqual(
            set(audit["final"]),
            {"verdict", "reason_code", "session_sha256", "evidence_sha256"},
        )
        self.assertEqual(audit["initial"]["verdict"], "BLOCK")
        self.assertEqual(audit["initial"]["reason_code"], "insufficient_context")
        self.assertEqual(audit["final"]["verdict"], "PASS")
        self.assertEqual(audit["final"]["reason_code"], "none")
        self.assertEqual(audit["retry_status"], "reviewed")
        self.assertEqual(audit["requested_ids"], requested)
        self.assertEqual(audit["included_ids"], requested)
        self.assertIn(requested[0], audit["issued_ids"])
        for key in ("session_sha256", "evidence_sha256"):
            self.assertRegex(audit["initial"][key], _SHA256_RE)
            self.assertRegex(audit["final"][key], _SHA256_RE)
        self.assertLessEqual(len(audit["issued_ids"]), 32)
        self.assertLessEqual(len(audit["requested_ids"]), 10)
        self.assertTrue(all(_ID_RE.fullmatch(item) for item in audit["issued_ids"]))
        self.assertTrue(all(_ID_RE.fullmatch(item) for item in audit["requested_ids"]))

        audit_json = json.dumps(audit, ensure_ascii=False, sort_keys=True)
        self.assertLessEqual(len(audit_json.encode("utf-8")), 4_096)
        persisted_review = json.dumps(review, ensure_ascii=False)
        for sentinel in (
            "AUDIT_ISSUE_BODY_SENTINEL_72",
            "AUDIT_REVIEWER_PROSE_SENTINEL_72",
            "AUDIT_FINAL_REVIEWER_PROSE_SENTINEL_72",
            "PINNED:file-00.txt",
        ):
            self.assertNotIn(sentinel, persisted_review)
        self.assertRegex(audit["initial"]["evidence_sha256"], _SHA256_RE)


if __name__ == "__main__":
    unittest.main()
