import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from factory import agents, branch, cli, issue_intake, preview, retry_policy, workflow
from factory import state as state_module
from factory.state import (
    FAILURE_CLASS_CODES,
    MAX_STAGE_ATTEMPTS,
    BlockedArtifactReplayError,
    RetryReasonRequiredError,
    StateError,
    Store,
)
from factory.sources import Repository


REVISION = "a" * 40
RAW = "RAW_EXCEPTION_SENTINEL_59"


class _ApprovedIssueIntakeAgents:
    def respond(self, stage, role, _instructions, _data, _schema):
        if stage != "issue_triage":
            raise AssertionError(f"Unexpected intake call: {stage} {role}")
        if role == "worker":
            return (
                {
                    "decision": "adopt",
                    "rationale": "The synthetic fixture issue is in scope.",
                    "reasons": ["synthetic fixture evidence"],
                    "dependencies": [],
                    "estimate_minutes": 10,
                    "reconsideration": "Revisit if the fixture changes.",
                },
                {"session_id": "failure-classification-intake-worker"},
            )
        if role == "reviewer":
            return (
                {
                    "verdict": "PASS",
                    "decision": "adopt",
                    "rationale": "The independent synthetic review supports adoption.",
                },
                {"session_id": "failure-classification-intake-reviewer"},
            )
        raise AssertionError(f"Unexpected intake role: {role}")


class FailureClassificationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = Store(Path(self.temporary.name) / "state")

    def factory(self):
        factory = object.__new__(workflow.Factory)
        factory.store = self.store
        factory.recipe = None
        factory.repo = SimpleNamespace(root=Path(self.temporary.name), state_dir=self.store.state_dir)
        return factory

    def fail_attempt(self, run_id, error, stage="analyze"):
        def fail(_state):
            raise error

        with self.assertRaises(StateError):
            self.store.run_stage(
                run_id,
                stage,
                fail,
                lambda _artifact, _state: self.fail("review should not run"),
            )

    def prepare_stage(self, run_id, target):
        for stage in workflow.STAGES[:workflow.STAGES.index(target)]:
            if stage == "graph":
                self.store.bind_issue(run_id, {
                    "number": 1, "title": "Synthetic issue", "body": "Synthetic body",
                    "url": "https://github.com/example/repo/issues/1",
                    "repository": "example/repo", "state": "OPEN",
                })
            def produce(state):
                if stage == "spec":
                    return {"recipe_digest": None, "acceptance_mapping_status": "unevaluated"}
                if stage == "implement":
                    edits = [{"path": "README.md", "content": "Synthetic documentation.\n"}]
                    graph_digest = state_module._digest(state["stages"]["graph"]["artifact"])
                    edit_digest = state_module._digest(edits)
                    recipe_digest = state_module._digest(None)
                    report = {
                        "schema_version": 1, "band": "low", "reasons": ["inert_document_only"],
                        "base_revision": state["revision"], "graph_digest": graph_digest,
                        "edit_digest": edit_digest, "recipe_digest": recipe_digest,
                        "changed_paths": ["README.md"], "affected_paths": ["README.md"],
                        "omissions": [], "investigation": {
                            "initial_reasons": [], "final_reasons": [], "reread_paths": [],
                        },
                    }
                    return {
                        "base_revision": state["revision"], "edits": edits, "graph_digest": graph_digest,
                        "edit_digest": edit_digest, "recipe_digest": recipe_digest, "change_risk": report,
                    }
                return {}

            self.store.run_stage(
                run_id, stage, produce,
                lambda _artifact, _state: {
                    "verdict": "PASS", "session_id": "fixture-review",
                    "evidence": ["reviewed"], "checks": [],
                },
            )

    @staticmethod
    def fail(message):
        raise AssertionError(message)

    def test_store_factory_and_cli_project_only_fixed_failure_classes(self):
        cases = (
            (agents.AgentTimeoutError, "model_timeout"),
            (agents.AgentResponseContractError, "response_contract"),
            (workflow.EditRejectedError, "edit_rejected"),
            (workflow.EditRejectedError, "control_path"),
            (workflow.EditRejectedError, "git_index_rejected"),
            (workflow.EditRejectedError, "git_tree_mismatch"),
            (workflow.SensitiveSourcePreflightError, "sensitive_path"),
            (
                workflow.RequirementEvidencePathMismatchError,
                "requirement_evidence_path_mismatch",
            ),
            (workflow.StartPointMismatchError, "start_point_mismatch"),
            (workflow.ClarificationReviewBlockedError, "unknown"),
            (workflow.UnknownCheckIdError, "unknown_check_id"),
            (workflow.PreviewStartError, "preview_start_failed"),
            (workflow.RepositoryTestFailedError, "repository_test_failed"),
            (workflow.RepositoryTestUnavailableError, "repository_test_unavailable"),
            (branch.SnapshotCapacityError, "snapshot_capacity_exceeded"),
            (workflow.IssueScopeIncompleteError, "issue_scope_incomplete"),
            (BlockedArtifactReplayError, "blocked_artifact_replay"),
            (RetryReasonRequiredError, "retry_reason_required"),
            (agents.AgentError, "unknown"),
            (branch.BranchError, "unknown"),
            (preview.PreviewError, "unknown"),
            (StateError, "unknown"),
        )
        self.assertEqual(
            set(expected for _error, expected in cases),
            set(FAILURE_CLASS_CODES),
        )
        for number, (error_type, expected) in enumerate(cases):
            with self.subTest(error=error_type.__name__):
                run_id = self.store.create(f"{number + 1:040x}")
                stage = (
                    "preview" if error_type is branch.SnapshotCapacityError
                    else "requirements" if error_type is workflow.IssueScopeIncompleteError
                    else "implement" if error_type is workflow.RepositoryTestFailedError
                    else "analyze"
                )
                if stage != "analyze":
                    self.prepare_stage(run_id, stage)
                if error_type is branch.SnapshotCapacityError:
                    error = error_type({
                        "total_bytes": 11, "limit_bytes": 10, "total_files": 2, "limit_files": 3,
                    })
                elif error_type is workflow.IssueScopeIncompleteError:
                    error = error_type("context_limit", 9, 2, ["docs/omitted.md", ".env"])
                elif error_type is workflow.UnknownCheckIdError:
                    error = error_type(["REQ-001"])
                elif error_type is workflow.EditRejectedError:
                    error = error_type(
                        RAW,
                        reason_code=expected,
                    )
                elif error_type in {BlockedArtifactReplayError, RetryReasonRequiredError}:
                    error = error_type("a" * 64, "b" * 64)
                elif error_type in {
                    workflow.RequirementEvidencePathMismatchError, workflow.StartPointMismatchError,
                }:
                    error = error_type()
                elif error_type is workflow.RepositoryTestFailedError:
                    error = error_type({
                        "check_id": "tests", "passed": False, "exit_code": 1,
                        "timed_out": False, "output": RAW,
                    })
                else:
                    error = error_type(RAW)
                self.fail_attempt(run_id, error, stage)
                state = self.store.load(run_id)
                attempt = state["stages"][stage]["history"][-1]
                self.assertEqual(attempt["failure_class"], expected)
                status = self.factory().status(run_id)
                self.assertEqual(status["stages"][stage]["status"], "failed")
                self.assertEqual(status["stages"][stage]["failure_class"], expected)
                safe = cli._safe_status(status)
                self.assertEqual(safe["stages"][stage]["failure_class"], expected)
                for projection in (status, safe):
                    history = projection["stages"][stage]["history"][-1]
                    self.assertEqual(history["failure_class"], expected)
                    if expected == "snapshot_capacity_exceeded":
                        self.assertEqual(history["snapshot_capacity"], error.snapshot_capacity)
                        self.assertNotIn("scope_diagnostic", history)
                    if expected == "issue_scope_incomplete":
                        self.assertEqual(history["scope_diagnostic"], {
                            "reason_code": "context_limit", "matched_count": 9,
                            "omitted_count": 2, "omitted_paths": ["docs/omitted.md"],
                        })
                        self.assertNotIn("snapshot_capacity", history)
                self.assertNotIn(RAW, json.dumps([status, safe]))

    def test_scoped_errors_in_wrong_stage_do_not_corrupt_persisted_state(self):
        errors = (
            branch.SnapshotCapacityError({
                "total_bytes": 11, "limit_bytes": 10, "total_files": 2, "limit_files": 3,
            }),
            workflow.IssueScopeIncompleteError("context_limit", 9, 1, ["docs/omitted.md"]),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__):
                run_id = self.store.create(REVISION)
                self.fail_attempt(run_id, error)
                state = self.store.load(run_id)
                attempt = state["stages"]["analyze"]["history"][-1]
                self.assertEqual(attempt["failure_class"], "unknown")
                self.assertNotIn("snapshot_capacity", attempt)
                self.assertNotIn("scope_diagnostic", attempt)
                self.assertEqual(cli._safe_status(self.factory().status(run_id))[
                    "stages"]["analyze"]["history"][-1]["failure_class"], "unknown")

    def test_record_failure_uses_the_same_stage_and_evidence_rules(self):
        capacity = branch.SnapshotCapacityError({
            "total_bytes": 11, "limit_bytes": 10, "total_files": 2, "limit_files": 3,
        })
        scope = workflow.IssueScopeIncompleteError("context_limit", 9, 1, ["docs/omitted.md"])
        malformed = branch.SnapshotCapacityError({
            "total_bytes": 11, "limit_bytes": 10, "total_files": 2, "limit_files": 3,
        })
        malformed.snapshot_capacity["total_bytes"] = True
        for stage, error, expected, evidence_key in (
            ("preview", capacity, "snapshot_capacity_exceeded", "snapshot_capacity"),
            ("implement", scope, "issue_scope_incomplete", "scope_diagnostic"),
            ("analyze", capacity, "unknown", None),
            ("analyze", scope, "unknown", None),
            ("preview", malformed, "unknown", None),
        ):
            with self.subTest(stage=stage, error=type(error).__name__, expected=expected):
                state = self.store.load(self.store.create(REVISION))
                self.store._record_failure(state, stage, error)
                attempt = state["stages"][stage]["history"][-1]
                self.assertEqual(attempt["failure_class"], expected)
                self.assertEqual(
                    {key for key in ("snapshot_capacity", "scope_diagnostic") if key in attempt},
                    {evidence_key} if evidence_key else set(),
                )

    def test_invalid_requirement_evidence_path_is_typed_private_and_not_retryable(self):
        factory = object.__new__(workflow.Factory)
        factory.repo = object()
        factory.store = self.store
        factory._self_host_grant = None
        private_path = "private-fixture/customer/secret.md"
        state = {
            "revision": REVISION,
            "issue": {"number": 1, "title": "Synthetic issue", "body": "Synthetic body"},
            "stages": {
                "analyze": {"artifact": {"files": [{"path": "README.md"}]}},
                "graph": {"artifact": {"summary": "Synthetic graph"}},
            },
        }
        issue_binding = {
            "intake_context": {},
            "issue_context": {"number": 1, "title": "Synthetic issue", "body": "Synthetic body"},
            "input_sha256": "b" * 64,
        }
        response = {
            "requirements": [
                {
                    "id": "REQ-001",
                    "text": "The synthetic requirement has a testable outcome.",
                    "source": "repository",
                    "evidence_paths": [private_path],
                }
            ]
        }

        with patch.object(workflow, "build_clarification_binding", return_value={}), patch.object(
            workflow, "_business_rule_bundle", return_value=(None, None)
        ), patch.object(workflow, "_source_context", return_value=[{"path": "README.md"}]), patch.object(
            workflow.clarification, "issue_evidence", return_value=[]
        ), patch.object(factory, "_business_rule_allowed_paths", return_value=set()), patch.object(
            factory, "_business_rule_source_paths", return_value=[]
        ), patch.object(factory, "_require_business_rule_source_context"), patch.object(
            factory, "_retry_feedback", return_value={}
        ), patch.object(factory, "_assert_issue_binding_current"), patch.object(
            factory, "_worker", return_value=(response, {"session_id": "synthetic-worker"})
        ):
            with self.assertRaises(workflow.RequirementEvidencePathMismatchError) as caught:
                factory._requirements(state, "d" * 32, issue_binding=issue_binding)

        self.assertEqual(
            str(caught.exception),
            "Requirement evidence must cite files in the approved source context",
        )
        self.assertNotIn(private_path, str(caught.exception))
        self.assertEqual(
            getattr(type(caught.exception), "factory_failure_class"),
            "requirement_evidence_path_mismatch",
        )

        run_id = self.store.create(REVISION)
        self.fail_attempt(run_id, caught.exception)
        persisted = self.store.load(run_id)
        status = self.factory().status(run_id)
        safe = cli._safe_status(status)
        self.assertEqual(
            persisted["stages"]["analyze"]["history"][-1]["failure_class"],
            "requirement_evidence_path_mismatch",
        )
        self.assertEqual(
            safe["stages"]["analyze"]["failure_class"],
            "requirement_evidence_path_mismatch",
        )
        self.assertNotIn(private_path, json.dumps([persisted, status, safe]))
        self.assertFalse(
            retry_policy.should_retry_transient(
                persisted,
                "analyze",
                max_stage_attempts=MAX_STAGE_ATTEMPTS,
                expected_attempt=1,
            )
        )

    def test_actual_adapter_timeout_uses_typed_timeout_error(self):
        with patch.object(agents, "DEFAULT_TIMEOUT", 0.1):
            with self.assertRaises(agents.AgentTimeoutError):
                agents._run_bounded(
                    [sys.executable, "-c", "import time; time.sleep(1)"],
                    cwd=Path(self.temporary.name),
                    environment=os.environ.copy(),
                    request=b"",
                )

    def test_response_json_and_schema_errors_are_typed_at_final_decode_boundary(self):
        agent = agents.CodexAgents(True)
        schema = {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
            "additionalProperties": False,
        }
        events = (
            b'{"type":"thread.started","thread_id":"fixture"}\n'
            b'{"type":"turn.completed"}\n'
        )

        def call(response, event_bytes=events):
            def run_bounded(argv, **_kwargs):
                Path(argv[argv.index("-o") + 1]).write_bytes(response)
                return 0, event_bytes, b""

            with patch.object(agents, "_minimal_environment", return_value=("codex", {"PATH": "/fixture"})), patch.object(
                agents,
                "_neutral_temp_dir",
                side_effect=lambda: tempfile.TemporaryDirectory(dir=self.temporary.name),
            ), patch.object(
                agents,
                "_probe_codex_runtime",
                return_value={"version": agents.SUPPORTED_CODEX_VERSION},
            ), patch.object(agents, "_run_bounded", side_effect=run_bounded):
                return agent.respond("analyze", "worker", "fixture", {}, schema)

        for response in (b'{"value":', b'{"wrong":"shape"}'):
            with self.subTest(response=response):
                with self.assertRaises(agents.AgentResponseContractError):
                    call(response)

        with self.assertRaises(agents.AgentError) as caught:
            call(b'{"value":"ok"}', b"not-json")
        self.assertNotIsInstance(caught.exception, agents.AgentResponseContractError)

    def test_codex_response_file_decode_is_typed_but_event_decode_stays_unknown(self):
        schema = {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
            "additionalProperties": False,
        }
        events = (
            b'{"type":"thread.started","thread_id":"fixture"}\n'
            b'{"type":"turn.completed"}\n'
        )

        def call(response, event_bytes=events):
            def run_bounded(argv, **_kwargs):
                Path(argv[argv.index("-o") + 1]).write_bytes(response)
                return 0, event_bytes, b""

            with patch.object(agents, "_minimal_environment", return_value=("codex", {"PATH": "/fixture"})), patch.object(
                agents,
                "_neutral_temp_dir",
                side_effect=lambda: tempfile.TemporaryDirectory(dir=self.temporary.name),
            ), patch.object(
                agents,
                "_probe_codex_runtime",
                return_value={"version": agents.SUPPORTED_CODEX_VERSION},
            ), patch.object(agents, "_run_bounded", side_effect=run_bounded):
                return agents.CodexAgents(True).respond("analyze", "worker", "fixture", {}, schema)

        with self.assertRaises(agents.AgentResponseContractError):
            call(b'{"value":')
        with self.assertRaises(agents.AgentError) as caught:
            call(b'{"value":"ok"}', b"not-json")
        self.assertNotIsInstance(caught.exception, agents.AgentResponseContractError)

    def test_response_contract_edit_and_preview_boundaries_are_typed(self):
        factory = object.__new__(workflow.Factory)
        factory._review_note = ContextVar("fixture_review_note", default=None)
        factory.agents = type(
            "InvalidAgent",
            (),
            {"respond": lambda *_args: ({"wrong": "shape"}, {"session_id": "fixture"})},
        )()
        with self.assertRaises(agents.AgentResponseContractError):
            factory._respond(
                "analyze",
                "worker",
                "fixture",
                {},
                {
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                    "additionalProperties": False,
                },
            )

        repo_root = Path(self.temporary.name) / "edit-fixture-repo"
        repo_root.mkdir()
        subprocess.run(
            ["git", "-C", str(repo_root), "init", "--initial-branch=main"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        subprocess.run(
            ["git", "-C", str(repo_root), "config", "user.email", "failure-fixture@example.invalid"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        subprocess.run(
            ["git", "-C", str(repo_root), "config", "user.name", "Failure Fixture"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        (repo_root / "README.md").write_text("fixture\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(repo_root), "add", "--", "README.md"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        subprocess.run(
            ["git", "-C", str(repo_root), "commit", "-m", "create failure fixture"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        factory.repo = Repository(repo_root)
        factory.recipe = None
        factory._self_host_grant = None
        factory._scoped_context_cache = {}
        factory._worker = lambda *_args: (
            {"summary": "fixture", "edits": [{"path": "README.md", "content": RAW}]},
            {"session_id": "worker-fixture"},
        )
        issue = {
            "number": 1,
            "title": "fixture",
            "body": "fixture",
            "url": "https://github.com/example/repo/issues/1",
            "state": "OPEN",
            "repository": "example/repo",
        }
        run_id = "c" * 32
        issue_intake.triage_and_record(
            issue_intake.IssueIntakeStore(factory.repo.state_dir),
            run_id,
            issue,
            _ApprovedIssueIntakeAgents(),
        )
        state = {
            "revision": factory.repo.revision,
            "issue": issue,
            "issue_sha256": issue_intake.canonical_sha256(issue),
            "stages": {
                "analyze": {"artifact": {"files": []}},
                "requirements": {"artifact": {"summary": "fixture", "requirements": []}},
                "spec": {"artifact": {"summary": "fixture", "criteria": []}},
            },
            "reviews": {},
        }
        with patch.object(workflow, "_source_context", return_value=[]), patch.object(
            workflow.branch,
            "validate_edits",
            side_effect=branch.EditValidationError(RAW),
        ):
            with self.assertRaises(workflow.EditRejectedError) as caught:
                factory._implement(state, run_id)
        self.assertNotIn(RAW, str(caught.exception))

        class BadDeployment:
            def __enter__(self):
                raise preview.PreviewError(RAW)

            def __exit__(self, *_args):
                return False

        with patch.object(workflow.preview, "deployment", return_value=BadDeployment()):
            with self.assertRaises(workflow.PreviewStartError) as caught:
                workflow._PreviewStartupBoundary(Path(self.temporary.name), {}).__enter__()
        self.assertNotIn(RAW, str(caught.exception))

        class GoodDeployment:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with patch.object(workflow.preview, "deployment", return_value=GoodDeployment()):
            with self.assertRaises(preview.PreviewError):
                with workflow._PreviewStartupBoundary(Path(self.temporary.name), {}):
                    raise preview.PreviewError(RAW)

    def test_retry_clears_current_failure_class_and_review_block_stays_distinct(self):
        run_id = self.store.create(REVISION)
        self.fail_attempt(run_id, agents.AgentTimeoutError(RAW))
        state = self.store.load(run_id)
        self.assertEqual(state["stages"]["analyze"]["history"][0]["failure_class"], "model_timeout")
        self.store.run_stage(
            run_id,
            "analyze",
            lambda _state: {},
            lambda _artifact, _state: {
                "verdict": "PASS",
                "session_id": "review-pass",
                "evidence": ["reviewed"],
                "checks": [],
            },
        )
        status = self.factory().status(run_id)
        self.assertEqual(status["stages"]["analyze"]["status"], "passed")
        self.assertNotIn("failure_class", status["stages"]["analyze"])
        safe = cli._safe_status(status)
        self.assertNotIn("failure_class", safe["stages"]["analyze"])
        attempts = self.store.load(run_id)["stages"]["analyze"]["history"]
        self.assertNotIn("failure_class", attempts[-1])

        blocked_id = self.store.create(REVISION)
        with self.assertRaisesRegex(StateError, "blocked by review"):
            self.store.run_stage(
                blocked_id,
                "analyze",
                lambda _state: {},
                lambda _artifact, _state: {
                    "verdict": "BLOCK",
                    "session_id": "review-block",
                    "evidence": ["independent review"],
                    "checks": [],
                },
            )
        blocked = self.factory().status(blocked_id)["stages"]["analyze"]
        self.assertEqual(blocked["status"], "blocked")
        self.assertNotIn("failure_class", blocked)

    def test_legacy_failed_attempt_without_class_reads_as_unknown(self):
        run_id = self.store.create(REVISION)
        state = self.store.load(run_id)
        cause = {"type": "StateError", "message": "legacy diagnostic"}
        state["stages"]["analyze"] = {
            "status": "failed",
            "attempts": 1,
            "history": [{"attempt": 1, "status": "failed", "cause": cause}],
            "cause": cause,
        }
        with closing(sqlite3.connect(self.store.run_dir(run_id) / "state.sqlite3")) as db:
            with db:
                Store._write_state(db, state)
        loaded = self.store.load(run_id)
        self.assertNotIn("failure_class", loaded["stages"]["analyze"]["history"][0])
        status = self.factory().status(run_id)
        self.assertEqual(status["stages"]["analyze"]["failure_class"], "unknown")
        self.assertEqual(cli._safe_status(status)["stages"]["analyze"]["failure_class"], "unknown")

    def test_malformed_legacy_failure_class_fails_closed(self):
        run_id = self.store.create(REVISION)
        self.fail_attempt(run_id, agents.AgentError(RAW))
        state = self.store.load(run_id)
        state["stages"]["analyze"]["history"][-1]["failure_class"] = {"raw": RAW}
        with closing(sqlite3.connect(self.store.run_dir(run_id) / "state.sqlite3")) as db:
            with db:
                Store._write_state(db, state)
        with self.assertRaisesRegex(StateError, "failure classification"):
            self.store.load(run_id)


if __name__ == "__main__":
    unittest.main()
