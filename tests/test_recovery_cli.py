"""CLI routing and redaction for verification recovery runs."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory.agents import AgentTimeoutError
from factory import cli
from factory.state import MAX_STAGE_ATTEMPTS, STAGES
from factory.workflow import Factory
from test_analysis_full_source import _make_repo
from test_workflow import FixtureAgents, skips_premise_check


OLD_RUN_ID = "0123456789abcdef0123456789abcdef"
NEW_RUN_ID = "fedcba9876543210fedcba9876543210"
_RECOVERY_KEYS = {
    "from_run",
    "classification",
    "reason_code",
    "candidate_commit",
    "verify_artifact_sha256",
    "verify_review_sha256",
    "snapshot_digest",
    "recipe_digest",
    "image_id",
}
_ACTIONS = {
    "candidate_revision_required": (
        "Start a fresh run with --recover-from <RUN_ID> and --allow-model-data; "
        "the new run starts with fresh approvals."
    ),
    "retry_environment": (
        "Retry verification with --run <RUN_ID> and --allow-model-data only for a temporary "
        "environment failure; the approved candidate, snapshot, recipe, and image remain pinned."
    ),
    "unknown": (
        "Review the saved verification evidence and bounded diagnostics; choose an explicit "
        "retry or a fresh run only after understanding what remains uncertain."
    ),
}


def _status(run_id=NEW_RUN_ID):
    return {
        "run_id": run_id,
        "revision": "a" * 40,
        "issue": None,
        "stages": {
            stage: {"status": "pending", "attempts": 0}
            for stage in STAGES
        },
        "checks": {},
        "verification_recovery": {
            "classification": "candidate_revision_required",
            "reason_code": "candidate_regression",
            "candidate_commit": "b" * 40,
            "check_id": "acceptance:heading",
            "action": "UNTRUSTED_ACTION_TEXT",
            "details": "UNTRUSTED_STATUS_TEXT",
        },
        "recovery": {
            "from_run": OLD_RUN_ID,
            "classification": "candidate_revision_required",
            "reason_code": "candidate_regression",
            "candidate_commit": "c" * 40,
            "verify_artifact_sha256": "d" * 64,
            "verify_review_sha256": "e" * 64,
            "snapshot_digest": "f" * 64,
            "recipe_digest": "0" * 64,
            "image_id": "sha256:" + "1" * 64,
            "reason": "UNTRUSTED_RECOVERY_TEXT",
            "issue_body": "UNTRUSTED_ISSUE_BODY",
        },
        "artifact": {"body": "UNTRUSTED_ARTIFACT_BODY"},
    }


def _attempt_history(status, count):
    return [{"attempt": attempt, "status": status} for attempt in range(1, count + 1)]


class _Factory:
    def __init__(self):
        self.calls = []
        self.stages = {
            stage: {"status": "pending", "attempts": 0}
            for stage in STAGES
        }

    def new_run(self, **kwargs):
        self.calls.append(("new_run", kwargs))
        return NEW_RUN_ID

    def status(self, run_id):
        self.calls.append(("status", run_id))
        result = _status(run_id)
        result["stages"] = self.stages
        return result

    def run_stage(self, run_id, stage):
        self.calls.append(("run_stage", run_id, stage))
        self.stages[stage] = {"status": "passed", "attempts": 1}


class _RequirementRetryAgents(FixtureAgents):
    """Synthetic responses for one deterministic refusal, timeout, and interrupt."""

    def __init__(self):
        super().__init__()
        self.requirements_workers = 0
        self.requirements_requests = []
        self.requirements_reviewers = 0

    def respond(self, stage, role, instructions, data, schema):
        if stage == "requirements" and role == "worker":
            self.requirements_workers += 1
            self.requirements_requests.append((instructions, data["prior_attempt_feedback"]))
            if self.requirements_workers == 2:
                raise AgentTimeoutError("SYNTHETIC_TIMEOUT_PROSE_SENTINEL")
            if self.requirements_workers == 3:
                raise KeyboardInterrupt
            response, metadata = super().respond(stage, role, instructions, data, schema)
            response["requirements"][0]["evidence_paths"] = [
                "private-fixture/customer/PRIVATE_SYNTHETIC_PATH_SENTINEL.md"
            ]
            return response, metadata
        if stage == "requirements" and role == "reviewer":
            self.requirements_reviewers += 1
        return super().respond(stage, role, instructions, data, schema)


class RecoveryCliTests(unittest.TestCase):
    def setUp(self):
        skips_premise_check(self)
        self.factory = _Factory()
        self.builder_calls = []

        def builder(repo, agents, recipe=None):
            self.builder_calls.append((repo, agents.allow_model_data, recipe))
            return self.factory

        self.factory_builder = builder

    def run_cli(self, args):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch("factory.cli.Repository", return_value=object()),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(args, factory_factory=self.factory_builder)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_parser_makes_run_and_recovery_sources_mutually_exclusive(self):
        args = cli.build_parser().parse_args(
            [
                "start",
                "--repo",
                ".",
                "--recover-from",
                OLD_RUN_ID,
                "--allow-model-data",
            ]
        )
        self.assertIsNone(args.run)
        self.assertEqual(args.recover_from, OLD_RUN_ID)

        for invalid_args in (
            ["start", "--repo", ".", "--run", OLD_RUN_ID, "--recover-from", OLD_RUN_ID],
            ["start", "--repo", ".", "--recover-from", "bad", "--allow-model-data"],
            ["start", "--repo", ".", "--recover-from", OLD_RUN_ID, "--reason", "text", "--allow-model-data"],
        ):
            with self.subTest(args=invalid_args), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    cli.build_parser().parse_args(invalid_args)

    def test_recovery_start_calls_only_explicit_core_keyword_and_uses_new_run(self):
        code, stdout, stderr = self.run_cli(
            [
                "start",
                "--repo",
                ".",
                "--recover-from",
                OLD_RUN_ID,
                "--allow-model-data",
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(self.factory.calls[0], ("new_run", {"recovery_from": OLD_RUN_ID}))
        self.assertEqual(
            [(call[1], call[2]) for call in self.factory.calls if call[0] == "run_stage"],
            [(NEW_RUN_ID, "analyze"), (NEW_RUN_ID, "graph")],
        )
        self.assertNotIn(("status", OLD_RUN_ID), self.factory.calls)
        self.assertFalse(any(call[0] == "run_stage" and call[1] == OLD_RUN_ID for call in self.factory.calls))
        output = json.loads(stdout)
        self.assertEqual(output["run_id"], NEW_RUN_ID)
        self.assertEqual(output["completed_through"], "graph")

    def test_ordinary_new_run_and_existing_resume_keep_their_old_call_shapes(self):
        code, stdout, stderr = self.run_cli(
            ["start", "--repo", ".", "--allow-model-data"]
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(self.factory.calls[0], ("new_run", {}))
        self.assertEqual(json.loads(stdout)["completed_through"], "graph")

        self.factory.calls.clear()
        code, stdout, stderr = self.run_cli(
            ["start", "--repo", ".", "--run", OLD_RUN_ID, "--allow-model-data"]
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertNotIn(("new_run", {}), self.factory.calls)
        self.assertTrue(any(call == ("status", OLD_RUN_ID) for call in self.factory.calls))
        self.assertTrue(
            any(call[0] == "run_stage" and call[1] == OLD_RUN_ID for call in self.factory.calls)
        )
        self.assertEqual(json.loads(stdout)["run_id"], OLD_RUN_ID)

    def test_model_consent_is_still_required_for_recovery_start(self):
        with patch("factory.cli.Repository") as repository, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                cli.main(
                    ["start", "--repo", ".", "--recover-from", OLD_RUN_ID],
                    factory_factory=self.factory_builder,
                )
        repository.assert_not_called()
        self.assertEqual(self.builder_calls, [])

    def test_status_projection_allowlists_recovery_and_uses_fixed_actionability(self):
        value = _status()
        safe = cli._safe_status(value)
        verification = safe["verification_recovery"]
        self.assertEqual(
            set(verification),
            {"classification", "reason_code", "candidate_commit", "check_id", "action"},
        )
        self.assertEqual(verification["action"], _ACTIONS["candidate_revision_required"])
        self.assertEqual(set(safe["recovery"]), _RECOVERY_KEYS)
        for raw_value in (
            "UNTRUSTED_ACTION_TEXT",
            "UNTRUSTED_STATUS_TEXT",
            "UNTRUSTED_RECOVERY_TEXT",
            "UNTRUSTED_ISSUE_BODY",
            "UNTRUSTED_ARTIFACT_BODY",
        ):
            self.assertNotIn(raw_value, json.dumps(safe, sort_keys=True))

        for classification, reason_code in (
            ("candidate_revision_required", "candidate_regression"),
            ("retry_environment", "temporary_environment_failure"),
            ("unknown", "insufficient_verification_evidence"),
        ):
            with self.subTest(classification=classification):
                value["verification_recovery"].update(
                    classification=classification,
                    reason_code=reason_code,
                    action="UNTRUSTED_ACTION_TEXT",
                )
                projected = cli._safe_status(value)["verification_recovery"]
                self.assertEqual(projected["action"], _ACTIONS[classification])

    def test_status_projection_drops_malformed_recovery_and_preserves_legacy(self):
        value = _status()
        value["verification_recovery"].update(
            classification="invented",
            reason_code="candidate_regression",
            candidate_commit="../../secret",
            check_id="invalid check id",
        )
        value["recovery"].update(from_run="../secret", image_id="not-an-image-id")
        safe = cli._safe_status(value)
        self.assertNotIn("verification_recovery", safe)
        self.assertNotIn("recovery", safe)

        value = _status()
        value["verification_recovery"].update(
            classification="unknown",
            reason_code="candidate_regression",
        )
        value["recovery"].update(reason_code="temporary_environment_failure")
        safe = cli._safe_status(value)
        self.assertNotIn("verification_recovery", safe)
        self.assertNotIn("recovery", safe)

        value = _status()
        value["verification_recovery"].update(
            candidate_commit="../../secret",
            check_id="invalid check id",
        )
        value["recovery"].update(
            verify_artifact_sha256="not-a-digest",
            unexpected="UNTRUSTED_STATUS_TEXT",
        )
        safe = cli._safe_status(value)
        self.assertNotIn("candidate_commit", safe["verification_recovery"])
        self.assertNotIn("check_id", safe["verification_recovery"])
        self.assertNotIn("recovery", safe)

        legacy = cli._safe_status({"run_id": NEW_RUN_ID, "revision": "a" * 40})
        self.assertNotIn("verification_recovery", legacy)
        self.assertNotIn("recovery", legacy)

    def test_status_at_attempt_limit_recommends_cause_resolution_and_fresh_run(self):
        cases = (
            ("failed", "stage_failed", "model_timeout"),
            ("blocked", "review_blocked", None),
            ("interrupted", "stage_interrupted", None),
        )
        for status_value, reason, failure_class in cases:
            with self.subTest(status=status_value):
                value = _status()
                stopped = {"status": status_value, "attempts": MAX_STAGE_ATTEMPTS}
                stopped["history"] = _attempt_history(status_value, MAX_STAGE_ATTEMPTS)
                if failure_class is not None:
                    stopped["failure_class"] = failure_class
                value["stages"]["graph"] = stopped
                value["stop_gate"] = {
                    "stage": "graph",
                    "status": status_value,
                    "reason": reason,
                }
                safe = cli._safe_status(value)
                action = safe["stop_gate"]["next_action"]
                self.assertIn("attempt limit", action.lower())
                self.assertIn("resolve the cause", action.lower())
                self.assertIn("fresh run", action.lower())
                self.assertIn("do not retry", action.lower())
                self.assertNotIn("rerun this stage", action.lower())
                if status_value == "interrupted":
                    self.assertIn("confirm the prior process has stopped", action.lower())
                self.assertEqual(safe["stop_gate"]["reason"], reason)
                self.assertEqual(safe["stages"]["graph"]["attempts"], MAX_STAGE_ATTEMPTS)
                if failure_class is not None:
                    self.assertEqual(safe["stages"]["graph"]["failure_class"], failure_class)

        for attempts in (True, 3.0, MAX_STAGE_ATTEMPTS + 1, None):
            with self.subTest(attempts=attempts):
                value = _status()
                value["stages"]["graph"] = {
                    "status": "failed",
                    "attempts": attempts,
                    "history": _attempt_history("failed", MAX_STAGE_ATTEMPTS),
                }
                value["stop_gate"] = {
                    "stage": "graph",
                    "status": "failed",
                    "reason": "stage_failed",
                }
                if attempts is None:
                    del value["stages"]["graph"]["attempts"]
                action = cli._safe_status(value)["stop_gate"]["next_action"]
                self.assertNotIn("reached its 3-attempt limit", action.lower())
                self.assertIn("do not retry this run", action.lower())

        under_limit = _status()
        under_limit["stages"]["graph"] = {
            "status": "failed",
            "attempts": MAX_STAGE_ATTEMPTS - 1,
            "history": _attempt_history("failed", MAX_STAGE_ATTEMPTS - 1),
        }
        under_limit["stop_gate"] = {
            "stage": "graph",
            "status": "failed",
            "reason": "stage_failed",
        }
        self.assertIn("rerun", cli._safe_status(under_limit)["stop_gate"]["next_action"].lower())

        malformed_history = _status()
        malformed_history["stages"]["graph"] = {
            "status": "failed",
            "attempts": 1,
            "history": [{"attempt": 1, "status": ["blocked"]}],
        }
        malformed_history["stop_gate"] = {
            "stage": "graph",
            "status": "failed",
            "reason": "stage_failed",
        }
        malformed_action = cli._safe_status(malformed_history)["stop_gate"]["next_action"]
        self.assertIn("do not retry this run", malformed_action.lower())

        inconsistent_history = _status()
        inconsistent_history["stages"]["graph"] = {
            "status": "blocked",
            "attempts": MAX_STAGE_ATTEMPTS,
            "history": [
                {"attempt": 1, "status": "passed"},
                {"attempt": 2, "status": "failed"},
                {"attempt": 3, "status": "blocked"},
            ],
        }
        inconsistent_history["stop_gate"] = {
            "stage": "graph",
            "status": "blocked",
            "reason": "review_blocked",
        }
        inconsistent_action = cli._safe_status(inconsistent_history)["stop_gate"]["next_action"]
        self.assertIn("do not retry this run", inconsistent_action.lower())
        self.assertNotIn("reached its 3-attempt limit", inconsistent_action.lower())

        clarification_wait = _status()
        clarification_wait["stages"]["requirements"] = {
            "status": "blocked",
            "attempts": MAX_STAGE_ATTEMPTS,
            "history": _attempt_history("blocked", MAX_STAGE_ATTEMPTS),
        }
        clarification_wait["clarification"] = {
            "status": "pending",
            "round": 1,
            "question_id": "q-" + "1" * 24,
        }
        clarification_wait["stop_gate"] = {
            "stage": "requirements",
            "status": "blocked",
            "reason": "requirements are waiting for operator clarification",
        }
        clarification_safe = cli._safe_status(clarification_wait)
        self.assertEqual(clarification_safe["stop_gate"]["reason"], "clarification_required")
        self.assertNotIn("attempt limit", clarification_safe["stop_gate"]["next_action"].lower())
        self.assertIn("provide an explicit answer", clarification_safe["stop_gate"]["next_action"])

        value = _status()
        value["stages"]["verify"] = {
            "status": "blocked",
            "attempts": MAX_STAGE_ATTEMPTS,
            "history": _attempt_history("blocked", MAX_STAGE_ATTEMPTS),
        }
        value["stop_gate"] = {
            "stage": "verify",
            "status": "blocked",
            "reason": "verification_retry_environment",
        }
        value["verification_recovery"] = {
            "classification": "retry_environment",
            "reason_code": "temporary_environment_failure",
            "candidate_commit": "b" * 40,
        }
        safe = cli._safe_status(value)
        action = safe["stop_gate"]["next_action"]
        self.assertIn("attempt limit", action.lower())
        self.assertIn("do not retry", action.lower())
        self.assertEqual(safe["stop_gate"]["reason"], "verification_retry_environment")
        self.assertEqual(
            safe["verification_recovery"]["reason_code"], "temporary_environment_failure"
        )
        self.assertEqual(safe["verification_recovery"]["action"], action)

        value["stages"]["verify"]["history"][-1]["review_unread"] = True
        safe = cli._safe_status(value)
        for action in (safe["stop_gate"]["next_action"], safe["verification_recovery"]["action"]):
            self.assertIn("This run stays stopped", action)
            self.assertNotIn("retry", action.lower())

        unknown_verify = _status()
        unknown_verify["stages"]["verify"] = {
            "status": "blocked",
            "attempts": True,
            "history": _attempt_history("blocked", MAX_STAGE_ATTEMPTS),
        }
        unknown_verify["stop_gate"] = {
            "stage": "verify",
            "status": "blocked",
            "reason": "verification_retry_environment",
        }
        unknown_verify["verification_recovery"] = {
            "classification": "retry_environment",
            "reason_code": "temporary_environment_failure",
            "candidate_commit": "b" * 40,
        }
        unknown_safe = cli._safe_status(unknown_verify)
        for action in (
            unknown_safe["stop_gate"]["next_action"],
            unknown_safe["verification_recovery"]["action"],
        ):
            self.assertIn("do not retry this run", action.lower())
            self.assertNotIn("--run", action)
            self.assertNotIn("retry verification", action.lower())

        for attempts in (MAX_STAGE_ATTEMPTS, True):
            with self.subTest(verification_interrupted_attempts=attempts):
                interrupted_verify = _status()
                interrupted_verify["stages"]["verify"] = {
                    "status": "interrupted",
                    "attempts": attempts,
                    "history": _attempt_history("interrupted", MAX_STAGE_ATTEMPTS),
                }
                interrupted_verify["stop_gate"] = {
                    "stage": "verify",
                    "status": "interrupted",
                    "reason": "verification_interrupted",
                }
                action = cli._safe_status(interrupted_verify)["stop_gate"]["next_action"]
                self.assertIn("confirm the prior process has stopped", action.lower())
                self.assertIn("do not retry", action.lower())
                if attempts == MAX_STAGE_ATTEMPTS:
                    self.assertIn("attempt limit", action.lower())
                    self.assertIn("fresh run", action.lower())
                else:
                    self.assertIn("attempt count and history are incomplete", action.lower())
                    self.assertNotIn("reached its 3-attempt limit", action.lower())

        candidate_recovery = _status()
        candidate_recovery["stages"]["verify"] = {
            "status": "blocked",
            "attempts": MAX_STAGE_ATTEMPTS,
            "history": _attempt_history("blocked", MAX_STAGE_ATTEMPTS),
        }
        candidate_recovery["stop_gate"] = {
            "stage": "verify",
            "status": "blocked",
            "reason": "verification_candidate_revision_required",
        }
        candidate_recovery["verification_recovery"] = {
            "classification": "candidate_revision_required",
            "reason_code": "candidate_regression",
            "candidate_commit": "b" * 40,
            "check_id": "acceptance.heading",
        }
        candidate_recovery["acceptance_mapping"] = {
            "status": "approved",
            "approval": "approved",
            "mapping_status": "evaluated",
            "plan_status": "bound",
            "attempt": 1,
            "artifact_sha256": "a" * 64,
            "recipe_digest": "c" * 64,
            "plan_sha256": "d" * 64,
            "acceptance_check_ids": ["acceptance.heading"],
            "requirements": [
                {
                    "requirement_id": "REQ-001",
                    "criterion_id": "AC-001",
                    "check_ids": ["acceptance.heading"],
                }
            ],
            "unmapped_requirement_ids": [],
            "unmapped_criterion_ids": [],
        }
        candidate_safe = cli._safe_status(candidate_recovery)
        candidate_action = candidate_safe["stop_gate"]["next_action"]
        self.assertIn("--recover-from <RUN_ID>", candidate_action)
        self.assertIn("fresh approvals", candidate_action)
        self.assertNotIn("Retry verification", candidate_action)
        self.assertEqual(candidate_safe["verification_recovery"]["action"], candidate_action)
        self.assertEqual(
            candidate_safe["acceptance_mapping"]["recipe_digest"], "c" * 64
        )

        for stage, reason, required_guidance in (
            (
                "preview",
                "operator_approval_required",
                "user's explicit approval",
            ),
            (
                "spec",
                "spec_review_blocked",
                "saved spec mapping",
            ),
        ):
            with self.subTest(reason=reason):
                value = _status()
                value["stages"][stage] = {
                    "status": "blocked",
                    "attempts": MAX_STAGE_ATTEMPTS,
                    "history": _attempt_history("blocked", MAX_STAGE_ATTEMPTS),
                }
                value["stop_gate"] = {
                    "stage": stage,
                    "status": "blocked",
                    "reason": reason,
                }
                action = cli._safe_status(value)["stop_gate"]["next_action"]
                self.assertIn("attempt limit", action.lower())
                self.assertIn("fresh run", action.lower())
                self.assertIn(required_guidance, action)

    def test_recipe_required_with_approved_binding_names_the_same_recipe(self):
        value = _status()
        value["acceptance_mapping"] = {
            "status": "approved",
            "approval": "approved",
            "mapping_status": "evaluated",
            "plan_status": "bound",
            "attempt": 1,
            "artifact_sha256": "a" * 64,
            "recipe_digest": "b" * 64,
            "plan_sha256": "c" * 64,
            "acceptance_check_ids": ["acceptance.heading"],
            "requirements": [
                {
                    "requirement_id": "REQ-001",
                    "criterion_id": "AC-001",
                    "check_ids": ["acceptance.heading"],
                }
            ],
            "unmapped_requirement_ids": [],
            "unmapped_criterion_ids": [],
        }
        value["stop_gate"] = {
            "stage": "preview",
            "status": "pending",
            "reason": "operator-authored preview recipe is required",
        }
        safe = cli._safe_status(value)
        action = safe["stop_gate"]["next_action"]
        self.assertIn("same operator-authored recipe", action)
        self.assertIn("approved specification", action)
        self.assertNotIn("b" * 64, action)

        no_approved_recipe = _status()
        no_approved_recipe["stop_gate"] = value["stop_gate"]
        generic = cli._safe_status(no_approved_recipe)["stop_gate"]["next_action"]
        self.assertNotIn("same operator-authored recipe", generic)

        unevaluated = _status()
        unevaluated["acceptance_mapping"] = {
            "status": "unevaluated",
            "approval": "approved",
            "mapping_status": "unevaluated",
            "plan_status": "not_assessed",
            "attempt": 1,
            "artifact_sha256": "a" * 64,
            "recipe_digest": None,
            "plan_sha256": None,
            "acceptance_check_ids": [],
            "requirements": [
                {"requirement_id": "REQ-001", "criterion_id": "AC-001", "check_ids": []}
            ],
            "unmapped_requirement_ids": [],
            "unmapped_criterion_ids": [],
        }
        unevaluated["stop_gate"] = {
            "stage": "preview",
            "status": "pending",
            "reason": "approved specification requires a fresh recipe-bound approval",
        }
        fresh_approval = cli._safe_status(unevaluated)["stop_gate"]
        self.assertEqual(fresh_approval["reason"], "fresh_spec_approval_required")
        self.assertIn("configured normalized recipe", fresh_approval["next_action"])
        self.assertNotIn("same operator-authored recipe", fresh_approval["next_action"])

    def test_status_revision_context_sanitizes_worktree_head(self):
        value = _status()
        value["worktree_head"] = "a" * 40
        safe = cli._safe_status(value)
        self.assertEqual(safe["revision"], "a" * 40)
        self.assertEqual(
            safe["revision_context"],
            {
                "worktree_head": "a" * 40,
                "comparison": "same",
                "uncommitted_changes_included": False,
            },
        )

        value["worktree_head"] = "b" * 64
        self.assertEqual(cli._safe_status(value)["revision_context"]["comparison"], "different")

        for invalid in ("../../secret", "A" * 40, True, {"oid": "a" * 40}, None):
            with self.subTest(worktree_head=invalid):
                value["worktree_head"] = invalid
                context = cli._safe_status(value)["revision_context"]
                self.assertIsNone(context["worktree_head"])
                self.assertEqual(context["comparison"], "unknown")
                self.assertFalse(context["uncommitted_changes_included"])
                self.assertNotIn(str(invalid), json.dumps(context, sort_keys=True))

        missing_pinned_revision = {"worktree_head": "a" * 40}
        context = cli._safe_status(missing_pinned_revision)["revision_context"]
        self.assertEqual(context["worktree_head"], "a" * 40)
        self.assertEqual(context["comparison"], "unknown")

    def test_operator_approval_gate_preserves_explicit_human_approval(self):
        value = _status()
        value["stop_gate"] = {
            "stage": "preview",
            "status": "pending",
            "reason": "operator_approval_required",
        }
        gate = cli._safe_status(value)["stop_gate"]
        self.assertEqual(gate["reason"], "operator_approval_required")
        self.assertIn("user's explicit approval", gate["next_action"])
        self.assertIn("before continuing", gate["next_action"])

    def test_factory_path_refusal_timeout_and_auto_retry_interrupt_are_publicly_bounded(self):
        with tempfile.TemporaryDirectory(prefix="factory-retry-cause-history-") as temporary:
            root = Path(temporary)
            repo = _make_repo(
                root / "repo",
                {
                    "README.md": "Synthetic workflow fixture.\n",
                    "index.html": "<h1>Checkout</h1>\n",
                },
            )
            issue_fixture = root / "issue.json"
            issue_fixture.write_text(
                json.dumps(
                    {
                        "number": 72,
                        "title": "Synthetic checkout requirement",
                        "body": "Change the visible synthetic checkout heading.",
                        "state": "OPEN",
                        "url": "https://github.com/example/project/issues/72",
                        "repository": "example/project",
                    }
                ),
                encoding="utf-8",
            )
            agents = _RequirementRetryAgents()
            factory = Factory(repo, agents)
            run_id = factory.new_run()
            factory.run_stage(run_id, "analyze")
            factory.run_stage(run_id, "graph")
            factory.bind_issue(run_id, "example/project#72", issue_fixture)
            intake = factory.triage_issue_intake(run_id)
            self.assertTrue(cli._issue_triage_allows_work(intake))
            self.assertNotEqual(
                intake["worker_session_id"], intake["reviewer_session_id"]
            )

            def invoke_factory_cli(arguments):
                stdout = io.StringIO()
                stderr = io.StringIO()

                def builder(_repo, _agents, _recipe):
                    return factory

                with (
                    patch("factory.cli.Repository", return_value=repo),
                    contextlib.redirect_stdout(stdout),
                    contextlib.redirect_stderr(stderr),
                ):
                    code = cli.main(arguments, factory_factory=builder)
                return code, stdout.getvalue(), stderr.getvalue()

            stage_args = [
                "stage",
                "requirements",
                "--repo",
                str(repo.root),
                "--run",
                run_id,
                "--allow-model-data",
            ]
            status_args = ["status", "--repo", str(repo.root), "--run", run_id]

            # A deterministic evidence-path refusal stays at attempt one; it
            # does not enter the timeout-only automatic retry path.
            code, _stdout, first_stderr = invoke_factory_cli(stage_args)
            self.assertEqual(code, 1)
            self.assertEqual(agents.requirements_workers, 1)
            self.assertEqual(agents.requirements_reviewers, 0)
            first_state = factory.store.load(run_id)
            first_stage = first_state["stages"]["requirements"]
            self.assertEqual(first_stage["attempts"], 1)
            self.assertEqual(first_stage["status"], "failed")
            self.assertEqual(
                first_stage["history"][0]["failure_class"],
                "requirement_evidence_path_mismatch",
            )
            code, first_status_stdout, first_status_stderr = invoke_factory_cli(status_args)
            self.assertEqual((code, first_status_stderr), (0, ""))
            first_public = json.loads(first_status_stdout)["status"]
            first_gate = first_public["stop_gate"]
            self.assertEqual(
                first_gate["failure_class"], "requirement_evidence_path_mismatch"
            )
            self.assertEqual(first_gate["attempts_used"], 1)
            self.assertEqual(first_gate["attempts_remaining"], MAX_STAGE_ATTEMPTS - 1)
            self.assertIn("requirements evidence", first_gate["next_action"].lower())
            self.assertNotIn("review", first_public["stages"]["requirements"])

            # The explicit second call persists one model timeout. Factory's
            # bounded automatic retry starts attempt three, where interruption
            # is durably recorded instead of producing a fourth request.
            with self.assertRaises(KeyboardInterrupt):
                invoke_factory_cli(stage_args)
            self.assertEqual(agents.requirements_workers, 3)
            self.assertEqual(agents.requirements_reviewers, 0)
            # Each retry says what was wrong, also after the timeout, without the path.
            first, *retries = agents.requirements_requests
            self.assertIsNone(first[1])
            self.assertNotIn("requirement_evidence_path_mismatch", first[0])
            for instructions, feedback in retries:
                self.assertEqual(feedback, {"failure_class": "requirement_evidence_path_mismatch"})
                self.assertIn("exactly from a path in source_files", instructions)
                self.assertNotIn("PRIVATE_SYNTHETIC_PATH_SENTINEL", instructions)
            final_state = factory.store.load(run_id)
            final_stage = final_state["stages"]["requirements"]
            self.assertEqual(final_stage["attempts"], MAX_STAGE_ATTEMPTS)
            self.assertEqual(
                [entry["status"] for entry in final_stage["history"]],
                ["failed", "failed", "interrupted"],
            )
            self.assertEqual(
                [entry.get("failure_class") for entry in final_stage["history"][:2]],
                ["requirement_evidence_path_mismatch", "model_timeout"],
            )
            self.assertEqual(
                final_stage["history"][2].get("cause_code"), "keyboard_interrupt"
            )

            code, final_status_stdout, final_status_stderr = invoke_factory_cli(status_args)
            self.assertEqual((code, final_status_stderr), (0, ""))
            final_public = json.loads(final_status_stdout)["status"]
            public_history = final_public["stages"]["requirements"]["history"]
            self.assertEqual(
                [entry["failure_class"] for entry in public_history[:2]],
                ["requirement_evidence_path_mismatch", "model_timeout"],
            )
            self.assertEqual(public_history[2]["status"], "interrupted")
            self.assertEqual(public_history[2]["interruption_reason"], "keyboard_interrupt")
            final_gate = final_public["stop_gate"]
            self.assertEqual(final_gate["attempts_used"], MAX_STAGE_ATTEMPTS)
            self.assertEqual(final_gate["attempts_remaining"], 0)
            self.assertIn("attempt limit", final_gate["next_action"].lower())
            self.assertIn("fresh run", final_gate["next_action"].lower())
            self.assertIn("do not retry", final_gate["next_action"].lower())

            # A further explicit stage request is rejected at the persisted
            # cap before calling the worker or changing the approved intake.
            code, _stdout, exhausted_stderr = invoke_factory_cli(stage_args)
            self.assertEqual(code, 1)
            self.assertEqual(agents.requirements_workers, 3)
            self.assertIn("operation_failed", exhausted_stderr)
            self.assertTrue(cli._issue_triage_allows_work(factory.triage_issue_intake(run_id)))
            diagnostic_material = json.dumps(
                [
                    first_status_stdout,
                    first_stderr,
                    first_status_stderr,
                    final_status_stdout,
                    final_status_stderr,
                    exhausted_stderr,
                ],
                ensure_ascii=False,
            )
            self.assertNotIn("PRIVATE_SYNTHETIC_PATH_SENTINEL", diagnostic_material)
            self.assertNotIn("SYNTHETIC_TIMEOUT_PROSE_SENTINEL", diagnostic_material)


if __name__ == "__main__":
    unittest.main()
