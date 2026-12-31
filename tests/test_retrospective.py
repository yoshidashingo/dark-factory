import contextlib
import json
import sqlite3
import time
import unittest
from contextlib import closing
from unittest.mock import patch

import test_clarification
import test_workflow
from factory import interventions, preview, retrospective
from factory.state import BlockedArtifactReplayError, StateError, Store, _digest
from test_interventions import CorrectedRequirementAgents, dispatch, fixture
from test_workflow import stops_at_a_block

PRIVATE = (*test_workflow.RequirementRepairAgents.candidate_texts, *test_workflow.RequirementRepairAgents.reviewer_texts,
           "Please change the heading", "The pinned artifact and its evidence", "approved checkout heading is visible")


DETAILS = ("reviewer_verdict", "checks_verdict", "stop_source", "reason_code", "feedback_ids", "failed_check_ids",
           "emitted_check_ids", "feedback_status", "feedback_registry", "requirement_repair", "prior_block",
           "regeneration")


def forget_review_details(state):
    """Leave only the verdicts, as versions before attempt details did."""
    for name, record in state["stages"].items():
        for entry in record["history"]:
            for key in DETAILS:
                entry.pop(key, None)
        review = state["reviews"].get(name)
        if review is not None:
            for key in (*DETAILS, "reviewer_feedback_ids"):
                review.pop(key, None)
            record["review_sha256"] = record["history"][-1]["review_sha256"] = _digest(review)


class FailingPreview(test_workflow.FakeDeployment):
    def __enter__(self):
        raise preview.PreviewError("synthetic environment failure SECRET-DETAIL")


class RetrospectiveTests(unittest.TestCase):
    def setUp(self):
        self.base = fixture(self, test_workflow.WorkflowTests)
        self.store = self.base.factory.store

    def build(self, run_id):
        return retrospective.build(self.store, run_id)

    def refused(self, run_id):
        with self.assertRaises(retrospective.RetrospectiveError) as caught:
            self.build(run_id)
        return caught.exception.reason_code

    def cli(self, action, run_id, *more):
        return dispatch(["retrospective", action, "--repo", str(self.base.repo_root), "--run", run_id, *more])

    def ready(self, agents):
        self.base.agent = agents
        factory = self.base.factory = test_workflow.Factory(self.base.repo, agents, test_workflow.recipe())
        run_id = factory.new_run()
        self.base.run_before_issue(run_id)
        factory.bind_issue(run_id, "example/project#7", self.base.fixture)
        self.base.triage_bound_issue(factory, run_id)
        return factory, run_id

    def finish(self, factory, run_id, stages):
        for stage in stages:
            factory.run_stage(run_id, stage)

    def stopped_in_preview(self):
        """Requirements are blocked, corrected and passed; preview then fails on its environment."""
        factory, run_id = self.ready(CorrectedRequirementAgents())
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "requirements")
        factory.run_stage(run_id, "requirements", retry_reason="review_feedback_applied")
        self.finish(factory, run_id, ("spec", "implement"))
        with patch("factory.workflow.preview.deployment", FailingPreview), self.assertRaises(StateError):
            factory.run_stage(run_id, "preview")
        return factory, run_id

    def completed(self):
        factory, run_id = self.ready(test_workflow.FixtureAgents())
        self.finish(factory, run_id, ("requirements", "spec", "implement", "preview", "verify", "report"))
        return factory, run_id

    def rewrite(self, run_id, change):
        """Change the saved state as an older version or another writer would have left it."""
        with closing(self.store._connect(run_id)) as db, db:
            state = json.loads(db.execute("SELECT payload FROM state").fetchone()[0])
            change(state)
            db.execute("UPDATE state SET payload=?", (json.dumps(state),))

    @stops_at_a_block
    def test_first_divergence_and_final_stop_are_separate(self):
        _factory, run_id = self.stopped_in_preview()
        value, stages = self.build(run_id), self.store.load(run_id)["stages"]
        blocked = stages["requirements"]["history"][0]
        first = value["facts"]["first_divergence"]
        self.assertEqual(first["status"], "confirmed")
        observed = first["observed"]
        self.assertEqual(observed["reason_code_source"], "reviewer_statement")
        self.assertEqual((observed["stage"], observed["attempt"], observed["status"], observed["reason_code"]),
                         ("requirements", 1, "blocked", "requirement_mismatch"))
        self.assertEqual([(item["requirement_id"], item["gap_kind"]) for item in observed["reviewer_statements"]],
                         [("REQ-001", "missing_behavior")])
        self.assertEqual(observed["reference"]["review_sha256"], blocked["review_sha256"])
        self.assertEqual(observed["reference"]["attempt_sha256"], interventions.digest(blocked))
        self.assertEqual(first["expected"]["prerequisites"], blocked["prerequisites"])
        self.assertIn("requirement-evidence", first["read_locally"])
        correction = value["facts"]["corrections"][0]
        self.assertEqual((correction["attempt"], correction["result"]), (2, "passed"))
        self.assertEqual(correction["corrects"], observed["reference"])
        final = value["facts"]["final_stop"]
        self.assertEqual((final["stage"], final["attempt"], final["failure_class"]),
                         ("preview", 1, "preview_start_failed"))
        self.assertEqual(value["end_point"]["outcome"], "stopped")
        # Order in time is not a cause.
        self.assertEqual(value["facts"]["relation_between_first_divergence_and_final_stop"], "not_established")
        self.assertEqual([(item["code"], item["confirmed"], item["support"]) for item in value["cause_hypotheses"]], [
            ("candidate_missing_behavior", False, "reviewer_statement_only_and_changed_candidate_passed"),
            ("environment_or_provider", False, "failure_code_only")])
        self.assertEqual(value["versions"]["base_revision"], self.base.repo.revision)
        self.assertEqual(value["interventions"]["categories"]["correction"]["count"], 1)

    def test_completed_run_shows_a_judgement_with_its_conditions(self):
        _factory, run_id = self.completed()
        value, state = self.build(run_id), self.store.load(run_id)
        self.assertEqual((value["end_point"]["outcome"], value["facts"]["first_divergence"]["status"]),
                         ("completed", "none"))
        self.assertEqual(value["cause_hypotheses"], [])
        judgements = value["facts"]["reusable_judgements"]
        self.assertEqual((judgements["status"], judgements["needed_evidence"]), ("supported", []))
        item = judgements["items"][0]
        self.assertEqual((item["requirement_id"], item["criterion_id"], item["check_ids"]),
                         ("REQ-001", "AC-001", ["review-heading"]))
        self.assertEqual([ref["artifact_sha256"] for ref in item["references"]],
                         [state["stages"][name]["artifact_sha256"] for name in ("requirements", "spec", "verify")])
        self.assertEqual(item["applies_when"], {
            "base_revision": state["revision"], "issue_sha256": state["issue_sha256"],
            "recipe_digest": state["stages"]["spec"]["artifact"]["recipe_digest"]})

    def test_old_run_with_only_a_pass_has_no_supported_judgement(self):
        _factory, run_id = self.completed()
        self.rewrite(run_id, forget_review_details)
        value = self.build(run_id)
        judgements = value["facts"]["reusable_judgements"]
        self.assertEqual((judgements["status"], judgements["items"]), ("insufficient_evidence", []))
        self.assertIn("independent_review_record", judgements["needed_evidence"])
        self.assertEqual(value["facts"]["first_divergence"]["status"], "undetermined")

    @stops_at_a_block
    def test_missing_reasons_make_an_unknown_range(self):
        _factory, run_id = self.stopped_in_preview()

        self.rewrite(run_id, forget_review_details)
        first = self.build(run_id)["facts"]["first_divergence"]
        self.assertEqual((first["status"], first["observed"]["stage"]), ("first_that_can_be_confirmed", "preview"))
        self.assertIn({"stage": "requirements", "attempt": 1, "status": "blocked", "missing": "review_record"},
                      first["unknown_before"])

        def forget_failure(state):
            state["stages"]["preview"]["history"][0]["failure_class"] = "unknown"

        self.rewrite(run_id, forget_failure)
        value = self.build(run_id)
        self.assertEqual(value["facts"]["first_divergence"]["status"], "undetermined")
        self.assertNotIn("observed", value["facts"]["first_divergence"])
        self.assertEqual([(item["code"], item["confirmed"]) for item in value["cause_hypotheses"]],
                         [("not_known", False)])

    @stops_at_a_block
    def test_attempt_refused_before_its_prerequisites_has_no_known_order(self):
        factory, run_id = self.ready(CorrectedRequirementAgents())
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "preview")  # Fails at once, and saves no time.
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "requirements")

        def name_reason(state):
            state["stages"]["preview"]["history"][0]["failure_class"] = "model_timeout"

        for missing in ("failure_reason", "attempt_order"):
            first = self.build(run_id)["facts"]["first_divergence"]
            self.assertEqual((first["status"], first["observed"]["stage"]),
                             ("first_that_can_be_confirmed", "requirements"))
            self.assertEqual(first["unknown_before"], [
                {"stage": "preview", "attempt": 1, "status": "failed", "missing": missing}])
            self.rewrite(run_id, name_reason)

    @stops_at_a_block
    def test_clock_set_back_does_not_hide_the_first_divergence(self):
        class BlockedSpecAgents(CorrectedRequirementAgents):
            def respond(self, stage, role, instructions, data, schema):
                response, metadata = super().respond(stage, role, instructions, data, schema)
                if stage == "spec" and role == "reviewer":
                    response.update(verdict="BLOCK", reason_code="requirement_mismatch", feedback_ids=["AC-001"])
                return response, metadata

        clock = time.time
        for back, status in ((0, "confirmed"), (3600, "first_that_can_be_confirmed")):
            with self.subTest(back):
                factory, run_id = self.ready(BlockedSpecAgents())
                with self.assertRaises(StateError):
                    factory.run_stage(run_id, "requirements")
                factory.run_stage(run_id, "requirements", retry_reason="review_feedback_applied")
                with patch("time.time", lambda: clock() - back):
                    with self.assertRaises(StateError):
                        factory.run_stage(run_id, "spec")
                    facts = self.build(run_id)["facts"]
                first = facts["first_divergence"]
                self.assertEqual((first["status"], first["observed"]["stage"], first["clock_contradicts_order"]),
                                 (status, "requirements", bool(back)))
                self.assertEqual(facts["final_stop"]["stage"], "spec")
                self.assertEqual(facts["relation_between_first_divergence_and_final_stop"], "not_established")

    def test_run_that_waits_for_an_answer_has_not_ended(self):
        base = fixture(self, test_clarification.ClarificationCLITests)
        run_id = base.start()[1]["run_id"]
        with self.assertRaises(retrospective.RetrospectiveError) as caught:
            retrospective.build(Store(base.repo.state_dir), run_id)
        self.assertEqual(caught.exception.reason_code, "run_waits_for_clarification")

    @stops_at_a_block
    def test_unresolved_and_foreign_references_are_not_facts(self):
        _factory, run_id = self.stopped_in_preview()

        def mix(state):
            entry = state["stages"]["requirements"]["history"][1]
            entry["regeneration"]["prior_review_sha256"] = "f" * 64
            entry["prior_block"]["review_sha256"] = "f" * 64

        self.rewrite(run_id, mix)
        self.assertEqual(self.refused(run_id), "run_history_unreadable")
        # With the store's own check out of the way, the reference still does not resolve.
        with closing(self.store._connect(run_id, read_only=True)) as db:
            state = self.store._read_state(db, run_id)
        with patch.object(self.store, "load", return_value=state):
            value = self.build(run_id)
        self.assertEqual(value["facts"]["corrections"], [])
        self.assertEqual([item["field"] for item in value["facts"]["unresolved_references"]],
                         ["regeneration", "prior_block"])
        self.assertNotIn("changed_candidate_passed", json.dumps(value["cause_hypotheses"]))

        self.rewrite(run_id, lambda saved: saved.update(run_id="e" * 32))
        self.assertEqual(self.refused(run_id), "run_history_unreadable")

    @stops_at_a_block
    def test_same_end_point_is_saved_once_and_a_resumed_run_gets_its_own(self):
        factory, run_id = self.stopped_in_preview()
        code, first, stderr = self.cli("create", run_id)
        self.assertEqual((code, first["created"]), (0, True), stderr)
        _code, again, _stderr = self.cli("create", run_id)
        self.assertEqual((again["created"], again["retrospective_id"]), (False, first["retrospective_id"]))
        self.assertEqual(again["retrospective"], first["retrospective"])
        self.finish(factory, run_id, ("preview", "verify", "report"))
        _code, second, _stderr = self.cli("create", run_id)
        listed = self.cli("show", run_id)[1]["retrospectives"]
        self.assertEqual([(item["retrospective_id"], item["end_point"]["outcome"], item["is_current_end_point"])
                          for item in listed],
                         [(first["retrospective_id"], "stopped", False), (second["retrospective_id"], "completed", True)])
        self.assertEqual(self.cli("show", run_id, "--id", first["retrospective_id"])[1]["retrospective"],
                         first["retrospective"])

    def test_unfinished_and_waiting_runs_are_refused(self):
        factory, run_id = self.ready(test_workflow.FixtureAgents())
        self.assertEqual(self.refused(run_id), "run_has_not_ended")
        self.finish(factory, run_id, ("requirements", "spec"))
        factory.require_operator_approval(run_id, "spec")
        self.assertEqual(self.refused(run_id), "run_waits_for_approval")
        reasons = []

        def produce(_state):
            reasons.append(self.refused(run_id))
            raise RuntimeError("stop")

        self.store.approve_stage(run_id, "spec")
        with self.assertRaises(StateError):
            self.store.run_stage(run_id, "implement", produce, lambda *_: None)
        self.assertEqual(reasons, ["run_is_running"])
        self.assertEqual(self.build(run_id)["facts"]["first_divergence"]["status"], "undetermined")
        _factory, done = self.completed()
        self.store.require_operator_approval(done, "report")
        self.assertEqual(self.refused(done), "run_waits_for_approval")

    def test_person_can_end_a_waiting_run_until_it_continues(self):
        factory, run_id = self.ready(test_workflow.FixtureAgents())
        interventions.declare(self.store, run_id, "run_stop", lambda *_: None)
        end = self.build(run_id)["end_point"]
        self.assertEqual((end["outcome"], end["stage"], end["attempt"]), ("stopped_by_person", "requirements", None))
        factory.run_stage(run_id, "requirements")
        self.assertEqual(self.refused(run_id), "run_has_not_ended")

    def test_confirmed_stop_does_not_end_a_run_whose_process_came_back(self):
        run_id = self.store.create(self.base.repo.revision)
        now = int(time.time() * 1000)

        def lease(until):
            def change(state):
                state["stages"]["analyze"]["active_lease"]["expires_at_ms"] = until
            self.rewrite(run_id, change)

        def produce(_state):
            lease(now - 1)
            self.assertEqual(self.refused(run_id), "run_is_running")
            interventions.declare(Store(self.store.state_dir), run_id, "run_stop", lambda *_: None)
            self.assertEqual(self.build(run_id)["end_point"]["outcome"], "stopped_by_person")
            lease(now + 100_000)
            self.assertEqual(self.refused(run_id), "run_is_running")
            return {"summary": "x"}

        with patch.object(Store, "hold_stage_admission", lambda *_: contextlib.nullcontext()):
            self.store.run_stage(run_id, "analyze", produce, lambda *_: {
                "verdict": "PASS", "evidence": ["ok"], "session_id": "r", "checks": []})

    def test_failures_keep_the_run_and_report_a_reason(self):
        _factory, run_id = self.completed()
        before = self.store.load(run_id)
        with patch.object(retrospective, "open_private_db", side_effect=sqlite3.OperationalError("disk full")):
            code, value, stderr = self.cli("create", run_id)
        self.assertEqual((code, value, json.loads(stderr)["reason_code"]), (1, None, "retrospective_not_saved"))
        self.assertEqual(self.cli("create", run_id)[0], 0)
        self.assertEqual(self.store.load(run_id), before)
        with closing(sqlite3.connect(self.store.state_dir / "retrospectives.sqlite3")) as db, db:
            db.execute("UPDATE retrospectives SET payload='{}'")
        code, _value, stderr = self.cli("show", run_id)
        self.assertEqual((code, json.loads(stderr)["reason_code"]), (1, "saved_retrospective_changed"))
        self.rewrite(run_id, lambda state: state["stages"]["spec"].pop("artifact"))
        code, _value, stderr = self.cli("create", run_id)
        self.assertEqual((code, json.loads(stderr)["reason_code"]), (1, "run_history_unreadable"))

    @stops_at_a_block
    def test_no_prose_is_copied(self):
        _factory, run_id = self.stopped_in_preview()
        text = json.dumps(self.cli("create", run_id)[1])
        text += (self.store.state_dir / "retrospectives.sqlite3").read_bytes().decode("latin-1")
        for private in (*PRIVATE, "SECRET-DETAIL", "synthetic environment failure"):
            self.assertNotIn(private, text)

    @stops_at_a_block
    def test_the_same_blocked_artifact_still_cannot_be_reviewed_again(self):
        factory, run_id = self.ready(test_workflow.FixtureAgents(block_once={"requirements"}))
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "requirements")
        self.assertEqual(self.cli("create", run_id)[0], 0)
        with self.assertRaises(BlockedArtifactReplayError):
            factory.run_stage(run_id, "requirements", retry_reason="review_feedback_applied")
        self.assertEqual(Store(self.base.repo.state_dir).load(run_id)["stages"]["requirements"]["attempts"], 2)


if __name__ == "__main__":
    unittest.main()
