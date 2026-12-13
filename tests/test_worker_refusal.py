"""Typed deterministic worker refusal feedback and redaction coverage."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import cli, issue_intake, sources, workflow
from factory.sources import Repository
from factory.state import StateError


_RECIPE = {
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
    "health_path": "/README.md",
    "checks": [
        {
            "id": "approved-check-60",
            "category": "acceptance",
            "description": "Check the approved fixture requirement.",
            "argv": ["python3", "-I", "-c", "pass"],
        }
    ],
}
_SOURCE_CANARY = "SOURCE_CONTEXT_CANARY_60"
_APPROVED_REFS = {"REQ-001", "approved-check-60", "README.md"}


class _QueueAgents:
    def __init__(self, workers):
        self.workers = list(workers)
        self.calls = []
        self.sequence = 0
        self.before_worker_response = None

    def respond(self, stage, role, instructions, data, schema):
        self.sequence += 1
        self.calls.append(
            {
                "stage": stage,
                "role": role,
                "instructions": instructions,
                "data": data,
                "schema": schema,
            }
        )
        metadata = {"session_id": f"worker-refusal-{self.sequence}"}
        if role == "reviewer":
            response = {
                "verdict": "PASS",
                "evidence": ["The fixture artifact passed review."],
                "reason_code": "none",
                "feedback_ids": [],
            }
            if "repair_findings" in schema.get("properties", {}):
                response["repair_findings"] = []
            return (
                response,
                metadata,
            )
        if self.before_worker_response is not None:
            self.before_worker_response()
        response = self.workers.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response, metadata


class _IssueAdoptionAgents:
    def respond(self, _stage, role, _instructions, _data, _schema):
        if role == "worker":
            response = {
                "decision": "adopt",
                "rationale": "The fixture issue has an actionable bounded scope.",
                "reasons": ["The requested change is testable."],
                "dependencies": [],
                "estimate_minutes": 30,
                "reconsideration": "Revisit if the approved scope changes.",
            }
            session_id = "worker-refusal-issue-worker"
        else:
            response = {
                "verdict": "PASS",
                "decision": "adopt",
                "rationale": "The independent issue decision matches the worker.",
            }
            session_id = "worker-refusal-issue-reviewer"
        return response, {"session_id": session_id}


class WorkerRefusalTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo_root = self.root / "repo"
        self.repo_root.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "factory-tests@example.invalid")
        self.git("config", "user.name", "Factory Tests")
        (self.repo_root / "README.md").write_text(
            _SOURCE_CANARY + "\nApproved pinned source.\n", encoding="utf-8"
        )
        self.git("add", "README.md")
        self.git("commit", "-qm", "initial fixture")
        self.repo = Repository(self.repo_root)
        self.revision = self.git_text("rev-parse", "HEAD")
        self.head_before = self.revision
        self.issue = {
            "number": 60,
            "title": "Worker refusal fixture",
            "body": "Exercise deterministic worker refusals.",
            "state": "OPEN",
            "url": "https://github.com/example/fixture/issues/60",
            "repository": "example/fixture",
        }

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo_root), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )

    def git_text(self, *args):
        return self.git(*args).stdout.decode("utf-8", "strict").strip()

    @staticmethod
    def spec_response(check_id="approved-check-60", *, summary="fixture", then="approved"):
        return {
            "summary": summary,
            "criteria": [
                {
                    "id": "AC-001",
                    "requirement_id": "REQ-001",
                    "given": "The fixture is loaded.",
                    "when": "The approved check runs.",
                    "then": then,
                    "check_ids": [check_id],
                }
            ],
            "lean": {
                "decision": "not_applicable",
                "property": "No state invariant is changed.",
                "scope": "The fixture specification.",
                "rationale": "The fixture only verifies a static input mapping.",
            },
        }

    @staticmethod
    def edit_response(path="README.md", *, content="Approved revision.\n", summary="fixture"):
        return {"summary": summary, "edits": [{"path": path, "content": content}]}

    def factory(self, workers):
        factory = workflow.Factory(self.repo, _QueueAgents(workers), _RECIPE)
        run_id = factory.new_run()
        factory.store.bind_issue(run_id, self.issue)
        analysis = sources.analyze(self.repo, self.revision)
        graph = sources.build_graph(analysis)
        graph["producer"] = {
            "kind": "deterministic_source",
            "operation": "build_graph",
        }
        stages = (
            ("analyze", analysis),
            ("graph", graph),
            (
                "requirements",
                {
                    "summary": "Use the approved README fixture.",
                    "requirements": [
                        {
                            "id": "REQ-001",
                            "text": "Preserve the approved fixture boundary.",
                            "source": "issue",
                            "evidence_paths": ["README.md"],
                        }
                    ],
                    "open_questions": [],
                },
            ),
        )
        for stage, artifact in stages:
            factory.store.run_stage(
                run_id,
                stage,
                lambda _state, artifact=artifact: artifact,
                lambda _artifact, _state, stage=stage: {
                    "verdict": "PASS",
                    "session_id": f"seed-{stage}",
                    "evidence": ["Seeded approved prerequisite."],
                    "checks": [],
                },
            )
        issue_intake.triage_and_record(
            issue_intake.IssueIntakeStore(self.repo.state_dir),
            run_id,
            self.issue,
            _IssueAdoptionAgents(),
        )
        return factory, run_id

    def assert_refusal_feedback(self, call, failure_class, forbidden=()):
        feedback = call["data"].get("prior_attempt_feedback")
        self.assertIsInstance(feedback, dict)
        serialized = json.dumps(feedback, sort_keys=True)
        self.assertLessEqual(len(serialized.encode("utf-8")), 2_048)
        self.assertEqual(feedback["failure_class"], failure_class)
        self.assertEqual(set(feedback), {"failure_class", "reference_ids"})
        references = feedback["reference_ids"]
        self.assertGreaterEqual(len(references), 1)
        self.assertLessEqual(len(references), 10)
        self.assertTrue(set(references).issubset(_APPROVED_REFS))
        for value in forbidden:
            self.assertNotIn(value, serialized)

    def test_unknown_check_id_is_fixed_redacted_and_retried_with_approved_refs(self):
        rejected_id = "UNAPPROVED_CHECK_CANARY_60"
        rejected_text = "CANDIDATE_TEXT_CANARY_60"
        factory, run_id = self.factory(
            [
                self.spec_response(rejected_id, then=rejected_text),
                self.spec_response(),
            ]
        )

        with self.assertRaises(StateError):
            factory.run_stage(run_id, "spec")
        failed = factory.store.load(run_id)["stages"]["spec"]["history"][0]
        self.assertEqual(failed["failure_class"], "unknown_check_id")
        self.assertEqual(failed["reference_ids"], ["REQ-001", "approved-check-60"])
        serialized_failure = json.dumps(failed, sort_keys=True)
        for value in (rejected_id, rejected_text, _SOURCE_CANARY):
            self.assertNotIn(value, serialized_failure)

        factory.run_stage(run_id, "spec")
        spec_calls = [
            call
            for call in factory.agents.calls
            if call["stage"] == "spec" and call["role"] == "worker"
        ]
        self.assertEqual(len(spec_calls), 2)
        self.assertIsNone(spec_calls[0]["data"]["prior_attempt_feedback"])
        self.assert_refusal_feedback(
            spec_calls[1], "unknown_check_id", (rejected_id, rejected_text, _SOURCE_CANARY)
        )
        self.assertIsNone(
            workflow.Factory._retry_feedback(
                factory.store.load(run_id),
                "implement",
                for_worker=True,
                approved_reference_ids=list(_APPROVED_REFS),
            )
        )

    def test_edit_boundary_uses_real_validator_and_same_stage_retry(self):
        rejected_path = "../OUTSIDE_EDIT_CANARY_60"
        rejected_text = "CANDIDATE_EDIT_TEXT_CANARY_60"
        factory, run_id = self.factory(
            [
                self.spec_response(),
                self.edit_response(
                    rejected_path, content="candidate body", summary=rejected_text
                ),
                self.edit_response(),
            ]
        )
        factory.run_stage(run_id, "spec")

        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement")
        failed = factory.store.load(run_id)["stages"]["implement"]["history"][0]
        self.assertEqual(failed["failure_class"], "edit_rejected")
        self.assertEqual(
            set(failed["reference_ids"]), {"REQ-001", "README.md", "approved-check-60"}
        )
        serialized_failure = json.dumps(failed, sort_keys=True)
        for value in (rejected_path, "candidate body", rejected_text, _SOURCE_CANARY):
            self.assertNotIn(value, serialized_failure)
        self.assertFalse((self.repo_root.parent / "OUTSIDE_EDIT_CANARY_60").exists())
        self.assertEqual(self.git_text("rev-parse", "HEAD"), self.head_before)

        factory.run_stage(run_id, "implement")
        implement_calls = [
            call
            for call in factory.agents.calls
            if call["stage"] == "implement" and call["role"] == "worker"
        ]
        self.assertEqual(len(implement_calls), 2)
        self.assert_refusal_feedback(
            implement_calls[1],
            "edit_rejected",
            (rejected_path, "candidate body", rejected_text, _SOURCE_CANARY),
        )
        self.assertEqual(self.git_text("rev-parse", "HEAD"), self.head_before)

    def test_final_path_collision_is_a_deterministic_edit_rejection(self):
        factory, run_id = self.factory(
            [
                self.spec_response(),
                self.edit_response("readme.md", content="Case collision.\n"),
                self.edit_response(),
            ]
        )
        factory.run_stage(run_id, "spec")

        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement")
        failed = factory.store.load(run_id)["stages"]["implement"]["history"][0]
        self.assertEqual(failed["failure_class"], "edit_rejected")
        self.assertEqual(
            set(failed["reference_ids"]), {"REQ-001", "README.md", "approved-check-60"}
        )

        factory.run_stage(run_id, "implement")
        implement_calls = [
            call
            for call in factory.agents.calls
            if call["stage"] == "implement" and call["role"] == "worker"
        ]
        self.assertEqual(len(implement_calls), 2)
        self.assert_refusal_feedback(implement_calls[1], "edit_rejected", ("readme.md",))

    def test_control_and_sensitive_edit_refusals_keep_typed_safe_status(self):
        cases = (
            (".claude/settings.json", "control_path"),
            (".agents/skills/helper.md", "control_path"),
            (".envrc", "sensitive_path"),
            (".env", "sensitive_path"),
        )
        for path, expected_failure in cases:
            with self.subTest(path=path):
                factory, run_id = self.factory(
                    [
                        self.spec_response(),
                        self.edit_response(path, content="synthetic local fixture\n"),
                    ]
                )
                factory.run_stage(run_id, "spec")
                with self.assertRaises(StateError):
                    factory.run_stage(run_id, "implement")

                status = factory.status(run_id)
                self.assertEqual(status["stages"]["implement"]["status"], "failed")
                self.assertEqual(
                    status["stages"]["implement"]["failure_class"],
                    expected_failure,
                )
                safe = cli._safe_status(status)
                self.assertEqual(
                    safe["stages"]["implement"]["failure_class"],
                    expected_failure,
                )

    def test_git_timeout_during_edit_validation_is_generic_and_has_no_refusal_feedback(self):
        factory, run_id = self.factory(
            [self.spec_response(), self.edit_response(), self.edit_response()]
        )
        factory.run_stage(run_id, "spec")

        real_run = subprocess.run
        timeout_patch = patch.object(
            workflow.branch.subprocess,
            "run",
            side_effect=lambda *args, **kwargs: _fail_git_timeout(
                real_run, *args, **kwargs
            ),
        )
        armed = {"value": False}

        def arm_timeout():
            if not armed["value"]:
                timeout_patch.start()
                armed["value"] = True

        factory.agents.before_worker_response = arm_timeout
        try:
            with self.assertRaises(StateError):
                factory.run_stage(run_id, "implement")
        finally:
            factory.agents.before_worker_response = None
            if armed["value"]:
                timeout_patch.stop()

        failed = factory.store.load(run_id)["stages"]["implement"]["history"][0]
        self.assertEqual(failed["failure_class"], "unknown")
        self.assertNotIn("reference_ids", failed)
        self.assertEqual(failed["cause"]["message"], "Pinned source could not be read safely")

        factory.run_stage(run_id, "implement")
        implement_calls = [
            call
            for call in factory.agents.calls
            if call["stage"] == "implement" and call["role"] == "worker"
        ]
        self.assertEqual(len(implement_calls), 2)
        self.assertIsNone(implement_calls[1]["data"]["prior_attempt_feedback"])

    def test_secret_candidate_is_not_persisted_or_retried_and_timeout_stays_generic(self):
        token = "ghp_" + "A" * 32
        candidate_text = "CREDENTIAL_CANDIDATE_CANARY_60"
        factory, run_id = self.factory(
            [
                self.spec_response(summary=f"{candidate_text} {token}"),
                self.spec_response(),
            ]
        )
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "spec")
        failed = factory.store.load(run_id)["stages"]["spec"]["history"][0]
        self.assertEqual(failed["failure_class"], "unknown")
        for value in (token, candidate_text):
            self.assertNotIn(value, json.dumps(failed, sort_keys=True))
        factory.run_stage(run_id, "spec")
        spec_calls = [
            call
            for call in factory.agents.calls
            if call["stage"] == "spec" and call["role"] == "worker"
        ]
        self.assertIsNone(spec_calls[1]["data"]["prior_attempt_feedback"])

        timeout_factory, timeout_run = self.factory(
            [
                sources_workflow_timeout(),
                self.spec_response(),
            ]
        )
        timeout_factory.run_stage(timeout_run, "spec")
        timeout_history = timeout_factory.store.load(timeout_run)["stages"]["spec"]["history"]
        timeout_failure = timeout_history[0]
        self.assertEqual(timeout_failure["failure_class"], "model_timeout")
        self.assertNotIn("reference_ids", timeout_failure)
        self.assertEqual(timeout_history[1]["status"], "passed")
        timeout_calls = [
            call
            for call in timeout_factory.agents.calls
            if call["stage"] == "spec" and call["role"] == "worker"
        ]
        self.assertEqual(len(timeout_calls), 2)
        self.assertIsNone(timeout_calls[1]["data"]["prior_attempt_feedback"])


def _fail_git_timeout(real_run, *args, **kwargs):
    command = args[0] if args else kwargs.get("args")
    if isinstance(command, (list, tuple)) and "--no-replace-objects" in command:
        raise subprocess.TimeoutExpired(command, timeout=kwargs.get("timeout", 1))
    return real_run(*args, **kwargs)


def sources_workflow_timeout():
    from factory.agents import AgentTimeoutError

    return AgentTimeoutError("fixture model timeout")


if __name__ == "__main__":
    unittest.main()
