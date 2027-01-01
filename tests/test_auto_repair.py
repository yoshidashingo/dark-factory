"""#214: unless --no-auto-repair is given, Factory repairs a BLOCK of requirements, spec or implement within the attempt limit."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from factory import cli, expectations, interventions, issue_intake, state, workflow
from factory.agents import AgentTimeoutError, AgentWireResponseContractError
from factory.state import AutoRepairStopped, RetryReasonRequiredError, ReviewUnreadError, StateError
from factory.workflow import Factory

import test_workflow as base
from test_clarification import ClarificationAgents


_NOTE = "REVIEW_NOTE_CANARY_214 the heading rule is missing."
_STAGES = ("requirements", "spec", "implement")


class Agents(base.FixtureAgents):
    """Answer the reviews of one stage from a queue, and give every candidate its own content."""

    def __init__(self, stage, reviews=()):
        super().__init__()
        self.stage = stage
        self.reviews = list(reviews)
        self.workers = 0
        self.worker_error = {}
        self.same_candidate = False
        self.ask_on = None

    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if role == "reviewer" and "question_review_required" in data:
            return ({
                "verdict": "PASS", "materiality": "material", "necessity_after_evidence": "necessary",
                "evidence_accuracy": "accurate", "conflict_accuracy": "not_applicable",
                "recommendation": "justified", "typed_rule_consistency": "not_applicable",
                "evidence": ["Checked the question."]}, metadata)
        if stage != self.stage:
            return response, metadata
        if role == "worker":
            self.workers += 1
            error = self.worker_error.get(self.workers)
            if error is not None:
                raise error
            number = 1 if self.same_candidate else self.workers
            if stage == "implement":
                response["edits"][0]["content"] = f"<h1>Checkout review {number}</h1>\n"
            else:
                response["summary"] = f"{response['summary']} Revision {number}."
                if stage == "requirements":
                    response["requirements"][0]["text"] += f" Revision {number}."
                    if self.ask_on == self.workers:
                        response["open_questions"] = [ClarificationAgents._behavior_question(
                            data["clarification_evidence"][0]["id"])]
                else:
                    response["criteria"][0]["then"] += f" Revision {number}."
            return response, metadata
        answer = self.reviews.pop(0) if self.reviews else "pass"
        if answer == "pass":
            return response, metadata
        if isinstance(answer, BaseException):
            raise answer
        cleared = answer == "cleared"
        obligation = data.get("prior_block_obligation")
        response.update(
            verdict="BLOCK", evidence=[_NOTE], reason_code="requirement_mismatch",
            feedback_ids=["REQ-001"])
        if "repair_findings" in schema["properties"]:
            response["repair_findings"] = []
        if "prior_block_resolution" in schema["properties"]:
            response["prior_block_resolution"] = base._prior_block_resolution(data, "BLOCK")
            if cleared:
                response["prior_block_resolution"]["feedback"][0]["disposition"] = "cleared"
                assert obligation["feedback_ids"]
        if answer == "broken":
            response["evidence"] = []
        return response, metadata


class AutoRepairTests(unittest.TestCase):
    setUp = base.WorkflowTests.setUp
    git = base.WorkflowTests.git
    git_text = base.WorkflowTests.git_text
    write_issue = base.WorkflowTests.write_issue

    def prepared(self, stage, reviews=()):
        """Return a run that is ready for ``stage``, with the agents that answer it."""
        agents = getattr(self, "agents_class", Agents)(stage, reviews)
        factory = Factory(self.repo, agents, base.recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        factory.triage_issue_intake(run_id)
        for earlier in _STAGES[:_STAGES.index(stage)]:
            factory.run_stage(run_id, earlier)
        return factory, agents, run_id

    @staticmethod
    def record(factory, run_id, stage):
        return factory.store.load(run_id)["stages"][stage]

    @staticmethod
    def rows(factory, run_id):
        with closing(sqlite3.connect(factory.store.run_dir(run_id) / state._DB_NAME)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='auto_repair_decisions'").fetchone() is None:
                return []
            return db.execute(
                "SELECT stage, blocked_attempt, decision, code FROM auto_repair_decisions "
                "ORDER BY blocked_attempt, next_started_at_ms").fetchall()

    def calls(self, agents, role):
        return [call for call in agents.calls if (call["stage"], call["role"]) == (agents.stage, role)]

    def repair(self, factory, run_id, stage, **kwargs):
        return factory.run_stage(run_id, stage, **kwargs)

    def stopped(self, factory, run_id, stage, code, **kwargs):
        with self.assertRaises(AutoRepairStopped) as caught:
            self.repair(factory, run_id, stage, **kwargs)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_a_stage_without_a_block_is_not_decided_on(self):
        factory, agents, run_id = self.prepared("requirements")
        with patch.object(factory.store, "resolve_auto_repair", side_effect=AssertionError):
            factory.run_stage(run_id, "requirements")
            factory.run_stage(run_id, "spec")

    def test_a_manual_retry_that_blocks_is_repaired(self):
        factory, agents, run_id = self.prepared("spec", ["block", "cleared"])
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "spec", auto_repair=False)
        factory.run_stage(run_id, "spec", retry_reason="review_feedback_applied")
        history = self.record(factory, run_id, "spec")["history"]
        self.assertEqual([item["status"] for item in history], ["blocked", "blocked", "passed"])
        self.assertEqual(
            [item["regeneration"]["reason_code"] for item in history[1:]],
            ["review_feedback_applied", "auto_repair"])

    def test_a_plain_rerun_of_an_old_block_without_notes_records_a_stop(self):
        factory, agents, run_id = self.prepared("spec", ["block"])
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "spec", auto_repair=False)
        with closing(sqlite3.connect(factory.store.run_dir(run_id) / state._DB_NAME)) as db:
            db.execute("DROP TABLE blocked_review_notes")  # as saved by an earlier version
            db.commit()
        self.stopped(factory, run_id, "spec", "review_unreadable")
        self.assertEqual(agents.workers, 1)
        self.assertEqual(self.rows(factory, run_id), [("spec", 1, "stop", "review_unreadable")])

    def test_block_then_pass_in_one_call_with_a_fresh_reviewer(self):
        for stage in _STAGES:
            with self.subTest(stage=stage):
                factory, agents, run_id = self.prepared(stage, ["block"])
                self.repair(factory, run_id, stage)
                record = self.record(factory, run_id, stage)
                self.assertEqual((record["status"], record["attempts"]), ("passed", 2))
                self.assertEqual(record["history"][1]["regeneration"]["reason_code"], "auto_repair")
                sessions = [call["session_id"] for call in self.calls(agents, "reviewer")]
                self.assertEqual(len(set(sessions)), 2)
                self.assertEqual(self.rows(factory, run_id), [(stage, 1, "continue", "blocked")])
                worker = self.calls(agents, "worker")[1]["data"]
                given = worker.get("previous_review") or worker["rejected_attempt"]
                self.assertIn(_NOTE, json.dumps(given))

    def test_repair_continues_while_findings_are_resolved_until_the_cap(self):
        for stage in _STAGES:
            with self.subTest(stage=stage):
                factory, agents, run_id = self.prepared(stage, ["block", "cleared", "block"])
                self.stopped(factory, run_id, stage, "attempts_exhausted")
                self.assertEqual(agents.workers, 3)
                self.assertEqual(self.record(factory, run_id, stage)["attempts"], 3)

    def test_no_progress_stops_and_a_new_call_consumes_nothing(self):
        factory, agents, run_id = self.prepared("spec", ["block", "block"])
        stopped = self.stopped(factory, run_id, "spec", "no_progress")
        self.assertIn("review-notes", stopped.notice)
        self.assertEqual(cli._fixed_notice(stopped), stopped.notice)
        self.stopped(Factory(self.repo, agents, base.recipe()), run_id, "spec", "no_progress")
        self.assertEqual(agents.workers, 2)
        self.assertEqual(self.record(factory, run_id, "spec")["attempts"], 2)
        self.assertIn(("spec", 2, "stop", "no_progress"), self.rows(factory, run_id))

    def test_214_a_repair_of_a_failure_cut_off_the_saved_list_is_progress(self):
        class Twelve(Agents):
            covered = [[1], [1, 12], range(1, 13)]

            def respond(self, stage, role, instructions, data, schema):
                response, metadata = super().respond(stage, role, instructions, data, schema)
                if role == "worker" and stage == "requirements":
                    first = response["requirements"][0]
                    response["requirements"] = [{**first, "id": f"REQ-{n:03d}"} for n in range(1, 13)]
                elif role == "worker" and stage == "spec":
                    first = response["criteria"][0]
                    response["criteria"] = [
                        {**first, "id": f"AC-{n:03d}", "requirement_id": f"REQ-{n:03d}"}
                        for n in self.covered[self.workers - 1]]
                return response, metadata

        agents = Twelve("spec")
        factory = Factory(self.repo, agents, base.recipe())
        run_id = factory.new_run()
        factory.run_stage(run_id, "analyze")
        factory.run_stage(run_id, "graph")
        factory.bind_issue(run_id, "example/project#7", self.fixture)
        factory.triage_issue_intake(run_id)
        factory.run_stage(run_id, "requirements")

        self.repair(factory, run_id, "spec")

        record = self.record(factory, run_id, "spec")
        self.assertEqual((record["status"], record["attempts"]), ("passed", 3))
        self.assertEqual(len(record["history"][0]["failed_check_ids"]), 10)

    def test_same_artifact_stops(self):
        for stage in _STAGES:
            with self.subTest(stage=stage):
                factory, agents, run_id = self.prepared(stage, ["block"])
                agents.same_candidate = True
                self.stopped(factory, run_id, stage, "same_artifact")
                self.assertEqual(agents.workers, 2)

    def test_block_without_usable_findings_stops_after_one_attempt(self):
        for stage in _STAGES:
            with self.subTest(stage=stage):
                factory, agents, run_id = self.prepared(stage, ["broken"])
                with self.assertRaises(StateError):
                    self.repair(factory, run_id, stage)
                self.assertEqual(agents.workers, 1)

    def test_refused_repair_stops(self):
        factory, agents, run_id = self.prepared("implement", ["block"])
        agents.worker_error[2] = workflow.sources.SourceError("synthetic refusal")
        self.stopped(factory, run_id, "implement", "not_repairable")
        self.assertEqual(agents.workers, 2)

    def test_the_cap_counts_a_timeout_a_manual_retry_and_a_resume(self):
        factory, agents, run_id = self.prepared("spec", ["block", "cleared"])
        agents.worker_error[1] = AgentTimeoutError("synthetic")
        self.stopped(factory, run_id, "spec", "attempts_exhausted")
        self.assertEqual(self.record(factory, run_id, "spec")["attempts"], 3)
        self.stopped(factory, run_id, "spec", "attempts_exhausted", retry_reason=None)
        self.assertEqual(agents.workers, 3)

    def test_a_timeout_in_an_auto_attempt_is_retried_as_auto(self):
        for stage in _STAGES:
            with self.subTest(stage=stage):
                factory, agents, run_id = self.prepared(stage, ["block"])
                agents.worker_error[2] = AgentTimeoutError("synthetic")
                self.repair(factory, run_id, stage)
                record = self.record(factory, run_id, stage)
                self.assertEqual(record["attempts"], 3)
                self.assertEqual(record["history"][2]["regeneration"]["reason_code"], "auto_repair")
                self.assertEqual([row[3] for row in self.rows(factory, run_id)], ["blocked", "timeout"])

    def test_214_a_timeout_retry_stops_when_the_findings_are_no_longer_deliverable(self):
        factory, agents, run_id = self.prepared("spec", ["block"])
        agents.worker_error[2] = AgentTimeoutError("synthetic")
        previous = factory._previous_review

        def gone_after_the_timeout(*args):
            return None if agents.workers >= 2 else previous(*args)

        with patch.object(factory, "_previous_review", gone_after_the_timeout):
            self.stopped(factory, run_id, "spec", "review_unreadable")
        self.assertEqual((agents.workers, self.record(factory, run_id, "spec")["attempts"]), (2, 2))

    def test_resume_continues_an_auto_timeout_that_ended_the_process(self):
        factory, agents, run_id = self.prepared("spec", ["block"])
        agents.worker_error[2] = AgentTimeoutError("synthetic")
        with patch.object(state.retry_policy, "should_retry_transient", return_value=False), \
                self.assertRaises(StateError):
            self.repair(factory, run_id, "spec")
        self.repair(Factory(self.repo, agents, base.recipe()), run_id, "spec")
        self.assertEqual(self.record(factory, run_id, "spec")["attempts"], 3)

    def test_resume_of_a_saved_block_continues(self):
        for stage in _STAGES:
            with self.subTest(stage=stage):
                factory, agents, run_id = self.prepared(stage, ["block"])
                with self.assertRaises(StateError):
                    factory.run_stage(run_id, stage, auto_repair=False)
                self.repair(Factory(self.repo, agents, base.recipe()), run_id, stage)
                self.assertEqual(self.record(factory, run_id, stage)["status"], "passed")

    def test_resume_after_interrupted_auto_attempt_stops_without_new_attempt(self):
        factory, agents, run_id = self.prepared("spec", ["block"])
        agents.worker_error[2] = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.repair(factory, run_id, "spec")
        self.stopped(factory, run_id, "spec", "interrupted")
        self.assertEqual((agents.workers, self.record(factory, run_id, "spec")["attempts"]), (2, 2))

    def orphaned(self):
        factory, agents, run_id = self.prepared("spec", ["block"])
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "spec", auto_repair=False)
        store = factory.store
        with closing(store._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            saved = store._read_state(db, run_id)
            token = "a" * 32
            store._begin_attempt(saved, "spec", token, hashlib.sha256(token.encode()).hexdigest(),
                                 store._prerequisite_digests(saved, state.STAGES.index("spec")))
            store._write_state(db, saved)
            db.commit()
        return factory, agents, run_id

    def test_orphan_is_marked_before_decision(self):
        factory, agents, run_id = self.orphaned()
        self.stopped(factory, run_id, "spec", "interrupted")
        self.assertEqual(self.record(factory, run_id, "spec")["status"], "interrupted")
        self.assertEqual(agents.workers, 1)

    def test_live_owner_is_neither_decided_nor_recorded(self):
        factory, agents, run_id = self.orphaned()
        before = factory.store.load(run_id)
        with state._RunFileLock(factory.store.run_dir(run_id) / "stage.lock"), \
                patch.object(state, "_BUSY_TIMEOUT_MS", 50), \
                self.assertRaisesRegex(StateError, "already owns"):
            self.repair(factory, run_id, "spec")
        self.assertEqual(factory.store.load(run_id), before)
        self.assertEqual(self.rows(factory, run_id), [])

    def test_manual_retry_timeout_keeps_operator_reason(self):
        factory, agents, run_id = self.prepared("spec", ["block"])
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "spec", auto_repair=False)
        agents.worker_error[2] = AgentTimeoutError("synthetic")
        self.repair(factory, run_id, "spec", retry_reason="review_feedback_applied")
        record = self.record(factory, run_id, "spec")
        self.assertEqual(record["history"][2]["regeneration"]["reason_code"], "review_feedback_applied")
        self.assertEqual(self.rows(factory, run_id), [])
        summary = interventions.summary(factory.store, factory.store.load(run_id))
        self.assertEqual([item["operation"] for item in summary["records"]], ["retry_review_feedback_applied"])

    def test_undeliverable_notes_stop(self):
        for stage, patched, value in (
            ("spec", "_previous_review", None),
            ("implement", "_rejected_attempt", None),
        ):
            with self.subTest(stage=stage):
                factory, agents, run_id = self.prepared(stage, ["block"])
                with patch.object(factory, patched, return_value=value):
                    self.stopped(factory, run_id, stage, "review_unreadable")
                self.assertEqual(agents.workers, 1)

    def test_notes_over_another_input_or_like_a_credential_are_not_delivered(self):
        factory, agents, run_id = self.prepared("spec", ["block"])
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "spec", auto_repair=False)
        saved = factory.store.load(run_id)
        binding = factory._approved_issue_binding(run_id, saved)
        self.assertTrue(factory._worker_review_feedback(run_id, saved, "spec", binding)[0])
        other = {**binding, "input_sha256": "0" * 64}
        self.assertFalse(factory._worker_review_feedback(run_id, saved, "spec", other)[0])
        with patch.object(workflow.sources, "_contains_obvious_secret", return_value=True):
            self.assertFalse(factory._worker_review_feedback(run_id, saved, "spec", binding)[0])

    def test_a_manual_spec_retry_receives_the_reviewer_notes(self):
        factory, agents, run_id = self.prepared("spec", ["block"])
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "spec", auto_repair=False)
        factory.run_stage(run_id, "spec", retry_reason="review_feedback_applied")
        first, second = self.calls(agents, "worker")
        self.assertNotIn("previous_review", first["data"])
        self.assertEqual(second["data"]["previous_review"], {"attempt": 1, "reviewer_notes": [_NOTE]})
        self.assertIn("not approval", second["instructions"])

    def test_no_blocked_attempt_needs_no_feedback(self):
        factory, agents, run_id = self.prepared("implement")
        with patch.object(factory, "_pinned_business_rule_bundle", side_effect=AssertionError):
            self.assertEqual(
                factory._worker_review_feedback(run_id, factory.store.load(run_id), "implement", None),
                (False, None))

    def test_fixed_notice_errors_are_not_masked(self):
        for error in (ReviewUnreadError("spec"), issue_intake.UnfinishedChangeError()):
            with self.subTest(error=type(error).__name__):
                factory, agents, run_id = self.prepared("spec", ["block"])
                original = factory._assert_issue_binding_current

                def check(*args, **kwargs):
                    if agents.workers == 1 and kwargs.get("phase") == "specification worker":
                        raise error
                    return original(*args, **kwargs)

                with patch.object(factory, "_assert_issue_binding_current", check), \
                        self.assertRaises(StateError) as caught:
                    self.repair(factory, run_id, "spec")
                self.assertNotIsInstance(caught.exception, AutoRepairStopped)
                self.assertTrue(workflow._keeps_its_own_notice(caught.exception))
                self.assertEqual([row[2] for row in self.rows(factory, run_id)], ["continue"])

    def test_an_approval_that_changes_between_attempts_stops_before_the_next_one(self):
        factory, agents, run_id = self.prepared("implement", ["block"])
        with patch.object(expectations, "require_approval",
                          side_effect=[None, StateError("synthetic approval needed")]), \
                self.assertRaisesRegex(StateError, "synthetic approval needed"):
            self.repair(factory, run_id, "implement")
        self.assertEqual(agents.workers, 1)

    def test_forged_auto_reason_is_refused_without_an_attempt(self):
        factory, agents, run_id = self.prepared("spec", ["block", "block"])
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "spec", auto_repair=False)
        for digest in (None, "0" * 64):
            with self.assertRaisesRegex(StateError, "not allowed"):
                factory.store.run_stage(
                    run_id, "spec", lambda _s: {}, lambda _a, _s: {},
                    retry_reason="auto_repair", auto_deliverable_sha256=digest)
        self.assertEqual(self.record(factory, run_id, "spec")["attempts"], 1)

    def test_opting_out_keeps_the_old_behaviour(self):
        factory, agents, run_id = self.prepared("spec", ["block"])
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "spec", auto_repair=False)
        with self.assertRaises(RetryReasonRequiredError):
            factory.run_stage(run_id, "spec", auto_repair=False)
        self.assertEqual(agents.workers, 2)
        self.assertEqual(self.rows(factory, run_id), [])

    def test_a_question_leaves_the_loop_and_costs_no_attempt(self):
        factory, agents, run_id = self.prepared("requirements", ["block"])
        agents.ask_on = 2
        result = self.repair(factory, run_id, "requirements")
        self.assertEqual(result["state"], "waiting_for_clarification")
        self.assertEqual(self.record(factory, run_id, "requirements")["attempts"], 1)
        summary = interventions.summary(factory.store, factory.store.load(run_id))
        self.assertFalse([item for item in summary["unmeasured"] if item["operation"] == "retry"])

    def test_no_person_is_recorded_and_no_reviewer_text_leaks(self):
        factory, agents, run_id = self.prepared("implement", ["block"])
        agents.worker_error[2] = workflow.sources.SourceError("synthetic refusal")
        events = []
        stopped = self.stopped(factory, run_id, "implement", "not_repairable", event_sink=events.append)
        saved = factory.store.load(run_id)
        summary = interventions.summary(factory.store, saved)
        self.assertEqual(summary["records"], [])
        self.assertFalse([item for item in summary["unmeasured"] if item["operation"] == "retry"])
        shown = json.dumps([events, cli._safe_status(factory.status(run_id)), saved,
                            self.rows(factory, run_id), stopped.notice], default=str)
        self.assertNotIn("REVIEW_NOTE_CANARY_214", shown)

    def test_status_shows_the_auto_repair_reason(self):
        factory, agents, run_id = self.prepared("spec", ["block"])
        self.repair(factory, run_id, "spec")
        status = cli._safe_status(factory.status(run_id))
        self.assertEqual(
            status["stages"]["spec"]["history"][1]["regeneration"]["reason_code"], "auto_repair")


class PremiseAgents(Agents):
    """Answer the premise request apart from the stage worker."""

    premise = None
    reuse = False
    question_id = None

    def respond(self, stage, role, instructions, data, schema):
        if schema is not workflow._PREMISE_SCHEMA:
            response, metadata = super().respond(stage, role, instructions, data, schema)
            if role == "reviewer" and self.reuse and any(call["role"] == "premise" for call in self.calls):
                metadata = {**metadata, "session_id": "premise-session"}
            if role == "worker" and "read_paths" in schema["properties"]:
                response.update(read_paths=[], search_terms=[])
            if role == "worker" and self.question_id is not None and stage == "requirements":
                response["clarification_resolutions"] = [{
                    "question_id": self.question_id, "disposition": "applied",
                    "requirement_ids": ["REQ-001"], "rationale": "Applied to the requirement."}]
            return response, metadata
        self.calls.append({"stage": stage, "role": "premise", "data": data})
        answer = self.premise(data) if callable(self.premise) else self.premise
        if isinstance(answer, BaseException):
            raise answer
        return answer, {"session_id": "premise-session", "executor_kind": "fixture"}


def _answer(statement="The heading alone satisfies the request.", path="issue", quote=None):
    def build(data):
        return {"statement": statement, "path": path,
                "quote": data["issue"]["title"] if quote is None else quote}
    return build


class PremiseCheckTests(unittest.TestCase):
    """#144: before the third attempt of a stage, its worker states the premise of the first two."""

    asks_premise = True
    agents_class = PremiseAgents
    setUp = base.WorkflowTests.setUp
    git = base.WorkflowTests.git
    git_text = base.WorkflowTests.git_text
    write_issue = base.WorkflowTests.write_issue
    prepared = AutoRepairTests.prepared
    calls = AutoRepairTests.calls
    record = staticmethod(AutoRepairTests.record)

    def run_three(self, stage, premise):
        factory, agents, run_id = self.prepared(stage, ("block", "cleared", "pass"))
        agents.premise = premise
        factory.run_stage(run_id, stage)
        return factory, agents, run_id

    def premise_calls(self, agents):
        return [call for call in agents.calls if call["role"] == "premise"]

    def test_144_the_premise_is_asked_only_after_a_review_block(self):
        for name, timed_out, reviews, asked in (
            ("two timeouts", (1, 2), (), 0),
            ("a block and a timeout", (2,), ("block",), 1),
        ):
            with self.subTest(name):
                factory, agents, run_id = self.prepared("implement", reviews)
                agents.premise = _answer()
                agents.worker_error = {number: AgentTimeoutError("synthetic") for number in timed_out}
                factory.run_stage(run_id, "implement")
                record = self.record(factory, run_id, "implement")
                self.assertEqual((record["status"], record["attempts"]), ("passed", 3))
                self.assertEqual(len(self.premise_calls(agents)), asked)


    def test_144_the_third_attempt_records_the_premise_and_only_its_worker_sees_it(self):
        for stage in ("requirements", "spec", "implement"):
            with self.subTest(stage):
                factory, agents, run_id = self.run_three(stage, _answer())
                self.assertEqual(len(self.premise_calls(agents)), 1)
                expected = {"attempt": 3, "statement": "The heading alone satisfies the request.", "verified": True}
                status = factory.status(run_id)["stages"][stage]
                self.assertEqual((status["status"], status["attempts"]), ("passed", 3))
                self.assertEqual(status["premise_check"], expected)
                self.assertEqual(cli._safe_status(factory.status(run_id))["stages"][stage]["premise_check"], expected)
                workers = self.calls(agents, "worker")
                self.assertEqual(["premise_check" in call["data"] for call in workers], [False, False, True])
                for call in self.calls(agents, "reviewer"):
                    self.assertNotIn("heading alone satisfies", json.dumps(call["data"]))
                # Older builds reject unknown state fields, so the record stays out of the state.
                self.assertNotIn("premise", json.dumps(factory.store.load(run_id)))

    def test_144_a_quote_of_a_supplied_source_line_is_verified(self):
        def premise(data):
            source = next(item for item in data["source_files"] if item["content"])
            line = max(source["content"].splitlines(), key=len).strip()
            return {"statement": "The page is the only file.", "path": source["path"], "quote": line}

        factory, _agents, run_id = self.run_three("implement", premise)
        self.assertTrue(factory.status(run_id)["stages"]["implement"]["premise_check"]["verified"])

    def test_144_no_answer_to_the_premise_request_stops_the_attempt(self):
        cases = {
            "timeout": (AgentTimeoutError("implement", "worker", 1), None),
            "wrong shape": ({"nothing": True}, None),
            "missing quote": (_answer(quote="This line is in no supplied file."), "The heading alone satisfies the request."),
            "secret": (_answer(statement="password = 'hunter2hunter2'"), None),
            "reviewer text": (_answer(statement="REVIEW_NOTE_CANARY_214 the heading rule is missing."), None),
        }
        for name, (premise, statement) in cases.items():
            with self.subTest(name):
                factory, _agents, run_id = self.run_three("implement", premise)
                status = factory.status(run_id)["stages"]["implement"]
                self.assertEqual((status["status"], status["attempts"]), ("passed", 3))
                self.assertEqual(status["premise_check"],
                                 {"attempt": 3, "statement": statement, "verified": False})

    def assert_reuse_refused(self, factory, run_id, stage):
        with self.assertRaises(StateError):
            factory.run_stage(run_id, stage)
        record = self.record(factory, run_id, stage)
        self.assertEqual(record["status"], "failed")
        self.assertRegex(record["cause"]["message"], "reused|independent session")

    def test_144_no_reviewer_may_answer_in_the_premise_session(self):
        digest = hashlib.sha256(b"premise-session").hexdigest()
        refused = AgentWireResponseContractError("Codex response did not match the response schema", session_sha256=digest)
        for stage, premise in (
            ("requirements", _answer()), ("spec", _answer()), ("implement", _answer()), ("spec", refused),
        ):
            with self.subTest(stage, answered=premise is not refused):
                factory, agents, run_id = self.prepared(stage, ("block", "cleared", "pass"))
                agents.premise, agents.reuse = premise, True
                self.assert_reuse_refused(factory, run_id, stage)
                self.assertEqual(self.record(factory, run_id, stage)["attempts"], 3)

    def test_144_a_later_stage_and_a_new_process_refuse_the_premise_session(self):
        factory, agents, run_id = self.run_three("requirements", _answer())
        agents.stage, agents.reuse = "spec", True
        self.assert_reuse_refused(Factory(self.repo, agents, base.recipe()), run_id, "spec")

    def test_144_the_premise_session_is_refused_when_it_cannot_be_saved(self):
        factory, agents, run_id = self.prepared("spec", ("block", "cleared", "pass"))
        agents.premise, agents.reuse = _answer(), True
        with patch.object(state.Store, "save_premise_check", side_effect=sqlite3.OperationalError("locked")):
            self.assert_reuse_refused(factory, run_id, "spec")

    def test_144_the_review_of_a_question_may_not_answer_in_the_premise_session(self):
        factory, agents, run_id = self.prepared("requirements", ("block", "cleared"))
        agents.premise, agents.reuse, agents.ask_on = _answer(), True, 3
        self.assert_reuse_refused(factory, run_id, "requirements")

    def test_144_a_statement_that_repeats_a_clarification_answer_is_not_kept(self):
        answer = "Show the heading only after the customer confirms."
        factory, agents, run_id = self.prepared("requirements", ("block", "cleared", "pass"))
        agents.ask_on = 1
        self.assertEqual(factory.run_stage(run_id, "requirements")["state"], "waiting_for_clarification")
        current = factory.store.load(run_id)
        agents.question_id = current["clarification"]["question"]["id"]
        factory.store.record_clarification_answer(
            run_id, agents.question_id, answer, workflow.build_clarification_binding(self.repo, run_id, current))
        agents.premise = _answer(statement=answer)
        factory.run_stage(run_id, "requirements")
        status = factory.status(run_id)["stages"]["requirements"]
        self.assertEqual((status["status"], status["attempts"]), ("passed", 3))
        self.assertEqual(status["premise_check"], {"attempt": 3, "statement": None, "verified": False})

    def test_144_an_interrupt_of_the_premise_request_ends_the_attempt(self):
        factory, agents, run_id = self.prepared("implement", ("block", "cleared"))
        agents.premise = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            factory.run_stage(run_id, "implement")
        record = self.record(factory, run_id, "implement")
        self.assertEqual((record["status"], record["attempts"]), ("interrupted", 3))
        self.assertEqual(len(self.calls(agents, "worker")), 2)

    def test_144_a_workspace_run_keeps_the_premise_session_out_of_its_capped_list(self):
        new_run = Factory.new_run
        for reuse in (False, True):
            with self.subTest(reuse=reuse):
                with patch.object(Factory, "new_run", lambda factory: new_run(factory, workspace=True)):
                    factory, agents, run_id = self.prepared("implement", ("block", "cleared", "pass"))
                agents.premise, agents.reuse = _answer(), reuse
                if reuse:
                    self.assert_reuse_refused(factory, run_id, "implement")
                    continue
                factory.run_stage(run_id, "implement")
                status = factory.status(run_id)["stages"]["implement"]
                self.assertEqual((status["status"], status["premise_check"]["verified"]), ("passed", True))
                sessions = self.record(factory, run_id, "implement")["history"][-1]["workspace"]["worker_session_sha256"]
                self.assertEqual(len(sessions), 1)
                self.assertNotIn(hashlib.sha256(b"premise-session").hexdigest(), sessions)

    def test_144_a_record_that_cannot_be_saved_does_not_stop_the_attempt(self):
        with patch.object(state.Store, "save_premise_check", side_effect=sqlite3.OperationalError("locked")):
            factory, agents, run_id = self.run_three("implement", _answer())
        status = factory.status(run_id)["stages"]["implement"]
        self.assertEqual(status["status"], "passed")
        self.assertNotIn("premise_check", status)
        with closing(sqlite3.connect(factory.store.run_dir(run_id) / state._DB_NAME)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='premise_checks'").fetchone())


if __name__ == "__main__":
    unittest.main()
