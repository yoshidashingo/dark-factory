import contextlib
import io
import json
import re
import shutil
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import test_clarification
import test_risk_approval
import test_workflow
from factory import cli, interventions, issue_intake, queue_dispatch, retrospective, state as state_module
from factory.agents import AgentTimeoutError
from factory.state import StateError, Store
from test_workflow import stops_at_a_block

MARKER = "Synthetic Person said the private phrase"


def fixture(case, kind):
    """Reuse the repository fixture of another test class without running its tests."""
    value = kind()
    value.setUp()
    case.addCleanup(value.doCleanups)
    return value


def dispatch(args, confirm=lambda *_: None, builder=None, stdin=None):
    """Run one command with a stand-in for the person at the terminal."""
    stdout, stderr = io.StringIO(), io.StringIO()
    with patch("sys.stdin", stdin or io.StringIO()), contextlib.redirect_stdout(stdout), \
            contextlib.redirect_stderr(stderr):
        code = cli._dispatch(cli.build_parser().parse_args(args), builder, confirm)
    return code, json.loads(stdout.getvalue()) if stdout.getvalue() else None, stderr.getvalue()


def refuse(*_args):
    raise cli.HumanConfirmationError("not confirmed")


class CorrectedRequirementAgents(test_workflow.RequirementRepairAgents):
    """The first requirements candidate lacks a behavior; the changed one passes."""

    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if stage == "requirements" and role == "reviewer" and len(self.requirement_worker_calls) == 2:
            response.update(verdict="PASS", reason_code="none", feedback_ids=[], repair_findings=[])
            response["prior_block_resolution"] = test_workflow._prior_block_resolution(data, "PASS")
        return response, metadata


class InterventionTests(unittest.TestCase):
    def setUp(self):
        self.base = fixture(self, test_workflow.WorkflowTests)
        self.store = self.base.factory.store

    def counts(self, value):
        return {name: (item["count"], item["measured"]) for name, item in value["categories"].items()}

    def cli(self, *args, confirm=lambda *_: None):
        return dispatch([args[0], *args[1:2], "--repo", str(self.base.repo_root), *args[2:]],
                        confirm, lambda *_args: self.base.factory)

    def show(self, run_id):
        code, value, stderr = self.cli("interventions", "show", "--run", run_id)
        self.assertEqual(code, 0, stderr)
        return value

    def approved_spec(self, agents):
        """Run through an approved specification, as an operator does."""
        self.base.agent = agents
        self.base.factory = test_workflow.Factory(self.base.repo, agents, test_workflow.recipe())
        factory = self.base.factory
        run_id = factory.new_run()
        self.base.run_before_issue(run_id)
        factory.bind_issue(run_id, "example/project#7", self.base.fixture)
        self.base.triage_bound_issue(factory, run_id)
        if isinstance(agents, CorrectedRequirementAgents):
            with self.assertRaises(StateError):
                factory.run_stage(run_id, "requirements")
            factory.run_stage(run_id, "requirements", retry_reason="review_feedback_applied")
        else:
            factory.run_stage(run_id, "requirements")
        factory.run_stage(run_id, "spec")
        factory.require_operator_approval(run_id, "spec")
        return run_id

    @stops_at_a_block
    def test_planned_approval_and_correction_are_counted_apart(self):
        run_id = self.approved_spec(test_workflow.FixtureAgents())
        zero = {name: (0, "full") for name in interventions.CATEGORIES}
        self.assertEqual(self.counts(self.show(run_id)), zero)
        self.assertEqual(self.cli("approval", "approve", "--run", run_id, "--stage", "spec", confirm=refuse)[0], 1)
        self.assertEqual(self.counts(self.show(run_id)), zero)
        self.assertEqual(self.cli("approval", "approve", "--run", run_id, "--stage", "spec")[0], 0)
        value = self.show(run_id)
        self.assertEqual(self.counts(value), {**zero, "planned_approval": (1, "full")})
        record, entry = value["records"][0], self.store.load(run_id)["stages"]["spec"]["history"][0]
        self.assertEqual((record["stage"], record["attempt"], record["assurance"]), ("spec", 1, "terminal_confirmed"))
        self.assertEqual(record["evidence"], {"artifact_sha256": entry["artifact_sha256"],
                                              "review_sha256": entry["review_sha256"], "gates": ["operator"]})

        corrected = self.approved_spec(CorrectedRequirementAgents())
        self.assertEqual(self.cli("approval", "approve", "--run", corrected, "--stage", "spec")[0], 0)
        value = self.show(corrected)
        self.assertEqual(self.counts(value), {**zero, "planned_approval": (1, "full"), "correction": (1, "full")})
        correction = next(item for item in value["records"] if item["category"] == "correction")
        blocked = self.store.load(corrected)["stages"]["requirements"]["history"][0]
        self.assertEqual((correction["stage"], correction["attempt"]), ("requirements", 2))
        self.assertEqual(correction["evidence"]["prior_review_sha256"], blocked["review_sha256"])
        self.assertEqual(correction["assurance"], "declared_with_retry_reason")

    def test_added_information_from_an_answer_survives_the_passed_stage(self):
        base = fixture(self, test_clarification.ClarificationCLITests)
        _code, first, _events = base.start()
        run_id = first["run_id"]
        store = Store(base.repo.state_dir)
        question = store.load(run_id)["clarification"]["question"]["id"]
        answer = ["clarify", "answer", "--repo", str(base.repo_root), "--run", run_id, "--question", question]
        self.assertEqual(dispatch(answer, refuse, stdin=io.StringIO(MARKER))[0], 1)
        self.assertEqual(interventions.summary(store, store.load(run_id))["records"], [])
        self.assertEqual(dispatch(answer, stdin=io.StringIO(MARKER))[0], 0)
        value = interventions.summary(store, store.load(run_id))
        self.assertEqual(value["categories"]["added_information"], {"count": 1, "measured": "full"})
        self.assertEqual(value["records"][0]["evidence"], {"question_id": question})
        # The stage has not started yet, so there is no attempt to name.
        self.assertEqual((value["records"][0]["stage"], value["records"][0]["attempt"]), ("requirements", None))
        with closing(store._connect(run_id)) as db:
            saved = json.dumps(db.execute("SELECT * FROM human_interventions").fetchall())
        self.assertNotIn("private phrase", saved + json.dumps(value))
        # The passed stage drops the saved question, but its artifact still names it.
        base.start(through="requirements", run_id=run_id)
        second = store.load(run_id)["clarification"]["question"]["id"]
        self.assertNotEqual(second, question)
        self.assertEqual(dispatch([*answer[:-1], second], stdin=io.StringIO("As soon as it loads"))[0], 0)
        base.start(through="requirements", run_id=run_id)
        state = store.load(run_id)
        self.assertEqual(state["stages"]["requirements"]["status"], "passed")
        self.assertNotIn("clarification", state)
        self.assertEqual(interventions.summary(store, state)["categories"]["added_information"],
                         {"count": 2, "measured": "full"})
        with closing(store._connect(run_id)) as db, db:
            db.execute("DELETE FROM human_interventions WHERE id=?", (value["records"][0]["id"],))
        lost = interventions.summary(store, state)
        self.assertEqual(lost["categories"]["added_information"], {"count": 1, "measured": "partial"})
        self.assertEqual(lost["unmeasured"][0]["evidence_id"], question)

    def test_issue_release_counts_once_and_keeps_names_out(self):
        base, run_id = self.base, self.store.create(self.base.repo.revision)
        issue = {"number": 7, "title": "t", "body": "b", "url": "https://github.com/example/project/issues/7",
                 "state": "open"}
        bound = self.store.bind_issue(run_id, issue)
        released = {"decision_id": "d" * 32, "release_id": "e" * 32}

        def release_hold(intake, *_args):
            with closing(intake._connect()) as db, db:
                intake._schema(db)
                db.execute("INSERT INTO intake_releases VALUES (?,?,?,?,?,?,1)", (
                    released["release_id"], run_id, bound["issue_sha256"], released["decision_id"], MARKER, MARKER))
            return dict(released, actor=MARKER, basis=MARKER)

        args = ["issue-release", "--repo", str(base.repo_root), "--run", run_id, "--decision-id", "d" * 32,
                "--actor", MARKER, "--basis", MARKER]
        with patch.object(issue_intake.IssueIntakeStore, "release_hold", release_hold):
            self.assertEqual(dispatch(args, refuse)[0], 1)
            self.assertEqual(self.show(run_id)["records"], [])
            self.assertEqual(dispatch(args)[0], 0)
        value = self.show(run_id)
        self.assertEqual(value["categories"]["added_information"], {"count": 1, "measured": "full"})
        self.assertEqual(value["records"][0]["evidence"], released)
        self.assertNotIn(MARKER, json.dumps(value))

    def blocked_then(self, produce, retry_reason="review_feedback_applied"):
        run_id = self.store.create(self.base.repo.revision)
        with self.assertRaises(StateError):
            self.store.run_stage(run_id, "analyze", lambda _: {"summary": "first"}, lambda *_: {
                "verdict": "BLOCK", "reviewer_verdict": "PASS", "checks_verdict": "BLOCK",
                "stop_source": "deterministic_only", "evidence": ["no"], "session_id": "r",
                "checks": [{"id": "check-1", "passed": False}], "reason_code": "other",
                "feedback_ids": ["check-1"], "reviewer_feedback_ids": []})
        with self.assertRaises((StateError, KeyboardInterrupt)):
            self.store.run_stage(run_id, "analyze", produce, lambda *_: None, retry_reason=retry_reason)
        return run_id

    def test_retry_reason_is_recorded_before_the_attempt_can_fail(self):
        for error in (AgentTimeoutError("t"), KeyboardInterrupt()):
            with self.subTest(type(error).__name__):
                run_id = self.blocked_then(Mock(side_effect=error))
                value = self.show(run_id)
                self.assertEqual((value["categories"]["correction"], value["unmeasured"]),
                                 ({"count": 1, "measured": "full"}, []))
                record = value["records"][0]
                self.assertEqual((record["stage"], record["attempt"], record["assurance"]),
                                 ("analyze", 2, "declared_with_retry_reason"))
                # The same correction, given again after the failure, is still one operation.
                self.store.run_stage(run_id, "analyze", lambda _: {"summary": "second"}, lambda *_: {
                    "verdict": "PASS", "evidence": ["ok"], "session_id": "r", "checks": []},
                    retry_reason="review_feedback_applied")
                again = self.show(run_id)
                self.assertEqual(again["categories"]["correction"], {"count": 1, "measured": "full"})
                self.assertEqual(again["records"][0]["id"], record["id"])
        run_id = self.blocked_then(Mock(side_effect=AgentTimeoutError("t")), "environment_recovered")
        value = self.show(run_id)
        self.assertEqual((value["categories"]["correction"]["count"], value["unmeasured"],
                          value["not_counted"]["retries_without_a_category"]), (0, [], 1))

    def test_refused_retry_is_not_counted(self):
        for candidate, reason in (("first", "review_feedback_applied"), ("second", None)):
            with self.subTest(reason):
                run_id = self.blocked_then(lambda _: {"summary": candidate}, reason)
                value = self.show(run_id)
                self.assertEqual((value["categories"]["correction"], value["unmeasured"]),
                                 ({"count": 0, "measured": "full"}, []))

    def test_interrupt_while_the_retry_reason_is_written_ends_the_attempt(self):
        with patch.object(interventions, "_save", side_effect=KeyboardInterrupt()):
            run_id = self.blocked_then(lambda _: self.fail("the model must not be called"))
        stage = self.store.load(run_id)["stages"]["analyze"]
        self.assertEqual((stage["status"], stage["attempts"]), ("interrupted", 2))
        self.assertEqual(self.show(run_id)["categories"]["correction"], {"count": None, "measured": "partial"})

    def test_retry_reason_that_was_not_recorded_is_a_gap(self):
        with patch.object(interventions, "_save", side_effect=sqlite3.OperationalError("disk full")):
            failed_write = self.blocked_then(Mock(side_effect=AgentTimeoutError("t")))
        old = self.blocked_then(Mock(side_effect=AgentTimeoutError("t")))
        with closing(self.store._connect(old)) as db, db:
            db.execute("DROP TABLE human_interventions")
        for run_id in (failed_write, old):
            value = self.show(run_id)
            self.assertEqual(self.store.load(run_id)["stages"]["analyze"]["attempts"], 2)
            for category in ("correction", "added_information"):
                self.assertEqual(value["categories"][category], {"count": None, "measured": "partial"})
                self.assertIn({"category": category, "operation": "retry", "stage": "analyze", "attempt": 2,
                               "reason": "retry_reason_not_saved"}, value["unmeasured"])

    def test_retry_row_must_name_the_block_before_it(self):
        run_id = self.blocked_then(Mock(side_effect=AgentTimeoutError("t")))
        interventions.note(self.store, self.store.load(run_id), "retry_declared", {
            "reason_code": "review_feedback_applied", "prior_review_sha256": "a" * 64,
            "attempt_started_at_ms": "1700000000000"}, "analyze")
        value = self.show(run_id)
        self.assertEqual((value["categories"]["correction"]["count"], value["invalid_records"]), (1, 1))

    @stops_at_a_block
    def test_correction_whose_attempt_a_question_undid_is_kept_after_the_pass(self):
        base = fixture(self, test_clarification.ClarificationCLITests)
        base.agents = test_clarification.ClarificationAgents(block_requirements_once=True)
        base.start(through="requirements")
        store = Store(base.repo.state_dir)
        run_id = next(path.name for path in store.runs_dir.iterdir())
        run = ["--repo", str(base.repo_root), "--run", run_id]

        def requirements(reason):
            base.command(["stage", "requirements", *run, "--allow-model-data", "--retry-reason", reason])

        def correction():
            return interventions.summary(store, store.load(run_id))["categories"]["correction"]

        def answer_until_passed():
            while "clarification" in (state := store.load(run_id)):
                self.assertEqual(state["stages"]["requirements"]["attempts"], 1)
                self.assertEqual(correction(), expected)
                question = state["clarification"]["question"]["id"]
                self.assertEqual(base.command(["clarify", "answer", *run, "--question", question],
                                              stdin=io.StringIO("As soon as it loads"))[0], 0)
                self.assertEqual(correction(), expected)
                requirements("independent_evidence_added")

        requirements("review_feedback_applied")
        self.assertIn("clarification", store.load(run_id))
        expected = {"count": 1, "measured": "full"}
        copy = base.root / "copy"
        shutil.copytree(store.run_dir(run_id), copy)
        answer_until_passed()
        state = store.load(run_id)
        self.assertEqual(state["stages"]["requirements"]["status"], "passed")
        value = interventions.summary(store, state)
        self.assertEqual((value["categories"]["correction"], value["unmeasured"]), (expected, []))
        # Two answers, and the reason that the operator gave with them.
        self.assertEqual(value["categories"]["added_information"], {"count": 3, "measured": "full"})

        # The same path without the row for the undone retry stays a gap after the pass.
        directory = store.run_dir(run_id)
        shutil.rmtree(directory)
        shutil.copytree(copy, directory)
        with closing(store._connect(run_id)) as db, db:
            db.execute("DELETE FROM human_interventions WHERE payload LIKE '%retry_declared%'")
        base.agents.requirements_workers = 2
        expected = {"count": None, "measured": "partial"}
        answer_until_passed()
        self.assertEqual(store.load(run_id)["stages"]["requirements"]["status"], "passed")
        self.assertEqual(correction(), expected)

    def test_question_before_the_block_undoes_no_retry(self):
        history = [{"attempt": 1, "status": "blocked", "review_sha256": "a" * 64, "started_at_ms": 1_700_000_000_000}]
        state = self.store.load(self.base.factory.new_run())
        question = "q-" + "1" * 24
        state["clarification"] = {"status": "answered", "question": {"id": question},
                                  "answers": [{"question_id": question}]}
        interventions.note(self.store, state, "clarification_answer", {"question_id": question}, "requirements")
        state["stages"]["requirements"].update(history=history, attempts=1, status="blocked")
        self.assertEqual(interventions.summary(self.store, state)["categories"]["correction"],
                         {"count": 0, "measured": "full"})

    def test_stop_whose_record_is_lost_stays_visible_until_it_is_recorded(self):
        run_id = self.base.factory.new_run()
        zero = {"count": 0, "measured": "full"}
        self.assertEqual(self.cli("interventions", "stop", "--run", run_id, confirm=refuse)[0], 1)
        self.assertEqual(self.show(run_id)["categories"]["stop"], zero)
        with patch.object(interventions, "_save", side_effect=sqlite3.OperationalError("disk full")):
            self.assertEqual(self.cli("interventions", "stop", "--run", run_id)[0], 1)
        value = self.show(run_id)
        self.assertEqual(value["categories"]["stop"], {"count": None, "measured": "partial"})
        self.assertEqual(value["unmeasured"], [{"category": "stop", "operation": "run_stop",
                                                "reason": "declaration_not_completed"}])
        self.assertEqual(value["categories"]["take_over"], zero)
        self.assertEqual(self.cli("interventions", "stop", "--run", run_id)[0], 0)
        value = self.show(run_id)
        self.assertEqual((value["categories"]["stop"], value["unmeasured"]), ({"count": 1, "measured": "full"}, []))

        asked, state = [], self.store.load(run_id)
        with patch.object(self.store, "_connect", side_effect=sqlite3.OperationalError("disk full")), \
                patch.object(self.store, "load", return_value=state), \
                self.assertRaises(interventions.InterventionError):
            interventions.declare(self.store, run_id, "manual_take_over", lambda *args: asked.append(args))
        self.assertEqual(asked, [])

    def test_any_failure_after_the_confirmation_leaves_a_trace(self):
        def move_on(run_id):
            self.store.run_stage(run_id, "analyze", lambda _: {"summary": "x"}, lambda *_: {
                "verdict": "PASS", "evidence": ["ok"], "session_id": "r", "checks": []})

        for reason, confirm, save in (
            ("record_not_saved", lambda _run_id: None, Mock(side_effect=StateError("Cannot open run state"))),
            ("run_changed_during_confirmation", move_on, interventions._save),
        ):
            with self.subTest(reason):
                run_id = self.base.factory.new_run()
                with patch.object(interventions, "_save", save), \
                        self.assertRaises(interventions.InterventionError) as caught:
                    interventions.declare(self.store, run_id, "run_stop", lambda *_: confirm(run_id))
                self.assertEqual(caught.exception.reason_code, reason)
                self.assertEqual(self.show(run_id)["categories"]["stop"], {"count": None, "measured": "partial"})

    def test_cancelled_stop_leaves_an_old_run_unmeasured(self):
        run_id = self.base.factory.new_run()
        with closing(self.store._connect(run_id)) as db, db:
            db.execute("DROP TABLE human_interventions")
        before = self.show(run_id)
        self.assertEqual(before["categories"]["stop"], {"count": None, "measured": "none"})
        self.assertEqual(self.cli("interventions", "stop", "--run", run_id, confirm=refuse)[0], 1)
        self.assertEqual(self.show(run_id), before)

    def test_stop_must_match_the_saved_attempts(self):
        run_id = self.approved_spec(test_workflow.FixtureAgents())
        self.assertEqual(self.cli("interventions", "stop", "--run", run_id)[0], 0)
        self.store.approve_stage(run_id, "spec")
        self.base.factory.run_stage(run_id, "implement")
        # The run went on, and the earlier stop still belongs to its history.
        self.assertEqual(self.show(run_id)["categories"]["stop"], {"count": 1, "measured": "full"})
        state = self.store.load(run_id)
        interventions._save(self.store, interventions._record(
            state, "run_stop", "implement", {"position_sha256": "a" * 64, "history_sha256": "b" * 64}))
        value = self.show(run_id)
        # A row that cannot be used also ends the claim that everything was measured.
        self.assertEqual((value["categories"]["stop"], value["invalid_records"]), ({"count": 1, "measured": "partial"}, 1))
        self.assertEqual(value["categories"]["take_over"], {"count": None, "measured": "partial"})

    def test_unreadable_row_ends_full_coverage(self):
        run_id = self.base.factory.new_run()
        self.assertEqual(self.show(run_id)["categories"]["stop"], {"count": 0, "measured": "full"})
        for identifier in ("damaged", "pending:run_stop:" + MARKER):
            with self.subTest(identifier):
                with closing(self.store._connect(run_id)) as db, db:
                    db.execute("DELETE FROM human_interventions WHERE id<>'measurement-start'")
                    db.execute("INSERT INTO human_interventions VALUES (?, '{')", (identifier,))
                value = self.show(run_id)
                self.assertEqual((value["categories"]["stop"], value["invalid_records"]),
                                 ({"count": None, "measured": "partial"}, 1))

    def test_no_stage_can_start_while_a_stop_is_recorded(self):
        run_id, held = self.base.factory.new_run(), []

        def save(*_args, **_kwargs):
            with self.assertRaises(StateError):
                Store(self.store.state_dir).run_stage(run_id, "analyze", lambda _: {"summary": "x"}, lambda *_: None)
            held.append(self.store.load(run_id)["stages"]["analyze"]["attempts"])
            return True

        with patch.object(interventions, "_save", save):
            interventions.declare(self.store, run_id, "run_stop", lambda *_: None)
        self.assertEqual(held, [0])

    def test_stop_and_take_over_need_a_person_and_are_separate(self):
        run_id = self.base.factory.new_run()
        self.base.factory.run_stage(run_id, "analyze")
        before = self.store.load(run_id)
        for action in ("stop", "take-over"):
            code, _value, stderr = self.cli("interventions", action, "--run", run_id, confirm=refuse)
            self.assertEqual((code, json.loads(stderr)["reason_code"]), (1, "human_confirmation_required"))
        self.assertEqual(self.show(run_id)["records"], [])
        seen = []
        self.assertEqual(self.cli("interventions", "stop", "--run", run_id, confirm=lambda *a: seen.append(a))[0], 0)
        self.assertEqual(self.cli("interventions", "take-over", "--run", run_id)[0], 0)
        repeated = self.cli("interventions", "stop", "--run", run_id)[1]
        self.assertFalse(repeated["created"])
        self.assertIn(run_id, seen[0][0])
        value = self.counts(self.show(run_id))
        self.assertEqual((value["stop"], value["take_over"]), ((1, "full"), (1, "full")))
        self.assertEqual(self.store.load(run_id), before)

    def test_interrupts_timeouts_and_blocks_are_not_a_persons_stop(self):
        run_id = self.store.create(self.base.repo.revision)
        for error in (KeyboardInterrupt(), AgentTimeoutError("timeout")):
            def produce(_state, error=error):
                raise error
            with self.assertRaises((KeyboardInterrupt, StateError)):
                self.store.run_stage(run_id, "analyze", produce, lambda *_: None)
        value = self.show(run_id)
        self.assertEqual(self.counts(value), {name: (0, "full") for name in interventions.CATEGORIES})
        self.assertEqual(value["not_counted"], {"interrupted_attempts": 1, "model_timeouts": 1,
                                                "retries_without_a_category": 0})
        self.assertIn("interrupt_without_a_confirmed_stop", value["not_observed"])

    def test_running_changed_and_complete_runs_cannot_be_declared_stopped(self):
        run_id = self.base.factory.new_run()
        reasons = []

        def attempt(confirm=lambda *_: None):
            with self.assertRaises(interventions.InterventionError) as caught:
                interventions.declare(self.store, run_id, "run_stop", confirm)
            reasons.append(caught.exception.reason_code)

        def produce(_state):
            attempt()
            return {"summary": "x"}

        passing = lambda *_: {"verdict": "PASS", "evidence": ["ok"], "session_id": "r", "checks": []}
        self.store.run_stage(run_id, "analyze", produce, passing)
        attempt(lambda *_: self.store.run_stage(run_id, "graph", lambda _s: {"summary": "y"}, passing))
        complete = self.store.load(run_id)
        for record in complete["stages"].values():
            record["status"] = "passed"
        with patch.object(self.store, "load", return_value=complete):
            attempt()
        self.assertEqual(reasons, ["stage_is_running", "run_changed_during_confirmation", "run_is_complete"])
        self.assertEqual(self.show(run_id)["records"], [])

    def test_finished_run_can_be_stopped_while_an_approval_is_open(self):
        run_id = self.approved_spec(test_workflow.FixtureAgents())
        factory = self.base.factory
        self.assertEqual(self.cli("approval", "approve", "--run", run_id, "--stage", "spec")[0], 0)
        for stage in ("implement", "preview", "verify", "report"):
            factory.run_stage(run_id, stage)

        def refusal(command, action):
            code, _value, stderr = self.cli(command, action, "--run", run_id)
            return code, json.loads(stderr)["reason_code"]

        self.assertEqual(refusal("interventions", "stop"), (1, "run_is_complete"))
        factory.require_operator_approval(run_id, "report")
        self.assertEqual(refusal("retrospective", "create"), (1, "run_waits_for_approval"))
        for action in ("stop", "take-over"):
            code, value, stderr = self.cli("interventions", action, "--run", run_id)
            self.assertEqual((code, value and value["created"]), (0, True), stderr)
        value = self.cli("retrospective", "create", "--run", run_id)[1]
        self.assertEqual(value["retrospective"]["end_point"]["outcome"], "stopped_by_person")
        # The person can still change their mind and approve the result.
        self.assertEqual(self.cli("approval", "approve", "--run", run_id, "--stage", "report")[0], 0)
        self.assertEqual(refusal("interventions", "stop"), (1, "run_is_complete"))
        value = self.cli("retrospective", "create", "--run", run_id)[1]
        self.assertEqual(value["retrospective"]["end_point"]["outcome"], "completed")

    def test_open_change_risk_approval_is_not_a_complete_run(self):
        base = fixture(self, test_risk_approval.RiskApprovalTests)
        run_id, _report = base._build_run()

        def outcomes():
            """Ask both users of the shared rule about the run, and about the same run with every stage passed."""
            passed = base.store.load(run_id)
            for record in passed["stages"].values():
                record["status"] = "passed"
            with self.assertRaises(retrospective.RetrospectiveError) as caught:
                retrospective.build(base.store, run_id)
            with patch.object(base.store, "load", return_value=passed), \
                    self.assertRaises(interventions.InterventionError) as refused:
                interventions.declare(base.store, run_id, "run_stop", refuse_with_code)
            return caught.exception.reason_code, refused.exception.reason_code

        def refuse_with_code(*_args):
            raise interventions.InterventionError("person_was_asked")

        self.assertEqual(outcomes(), ("run_waits_for_approval", "person_was_asked"))
        base.store.approve_stage(run_id, "implement", rollback_plan=test_risk_approval.ROLLBACK_PLAN)
        self.assertEqual(outcomes(), ("run_has_not_ended", "run_is_complete"))

    def test_abandoned_queue_entry_is_a_stop_and_a_lost_record_is_visible(self):
        entry = queue_dispatch.add(self.base.repo, "example/repo#1")
        run_id = self.store.create(self.base.repo.revision)
        intake = issue_intake.IssueIntakeStore(self.base.repo.state_dir)
        claim = queue_dispatch._claim(intake, self.base.repo, issue_intake.canonical_repo_key(self.base.repo), 1, set())
        queue_dispatch._update(intake, claim, "held", "stage_failed", run_id=run_id)
        claim["lock"].close()
        queue_dispatch.abandon(self.base.repo, entry["queue_id"], lambda *_: None)
        value = self.show(run_id)
        self.assertEqual(value["categories"]["stop"], {"count": 1, "measured": "full"})
        self.assertEqual(value["records"][0]["evidence"], {"queue_id": entry["queue_id"]})
        with closing(self.store._connect(run_id)) as db, db:
            db.execute("DELETE FROM human_interventions WHERE id != ?", (interventions._START_ID,))
        value = self.show(run_id)
        self.assertEqual(value["categories"]["stop"], {"count": None, "measured": "partial"})
        self.assertEqual(value["unmeasured"][0]["operation"], "queue_abandon")

    def test_reading_again_and_importing_again_do_not_add_a_count(self):
        run_id = self.approved_spec(test_workflow.FixtureAgents())
        for _ in range(2):
            self.store.approve_stage(run_id, "spec")
        first = self.show(run_id)
        self.assertEqual((first["categories"]["planned_approval"], first["invalid_records"]),
                         ({"count": 1, "measured": "full"}, 0))
        with closing(self.store._connect(run_id, read_only=True)) as db:
            row = db.execute("SELECT payload FROM human_interventions WHERE id=?", (first["records"][0]["id"],)).fetchone()
        self.assertFalse(interventions._save(self.store, json.loads(row[0])))
        self.assertEqual(self.show(run_id), first)

    def test_two_independent_approvals_of_one_attempt_count_twice(self):
        base = fixture(self, test_risk_approval.RiskApprovalTests)
        run_id, _report = base._build_run()
        base.store.approve_stage(run_id, "implement", rollback_plan=test_risk_approval.ROLLBACK_PLAN)
        base.store.require_operator_approval(run_id, "implement")
        base.store.approve_stage(run_id, "implement")
        value = interventions.summary(base.store, base.store.load(run_id))
        self.assertEqual(value["categories"]["planned_approval"], {"count": 2, "measured": "full"})
        self.assertEqual([(item["attempt"], item["evidence"]["gates"]) for item in value["records"]],
                         [(1, ["change_risk"]), (1, ["operator"])])
        together, _report = base._build_run()
        base.store.require_operator_approval(together, "implement")
        base.store.approve_stage(together, "implement", rollback_plan=test_risk_approval.ROLLBACK_PLAN)
        value = interventions.summary(base.store, base.store.load(together))
        self.assertEqual(value["categories"]["planned_approval"]["count"], 1)

    def test_old_run_is_not_measured_rather_than_zero(self):
        run_id = self.approved_spec(test_workflow.FixtureAgents())
        with closing(self.store._connect(run_id)) as db, db:
            db.execute("DROP TABLE human_interventions")
        value = self.show(run_id)
        for category in ("planned_approval", "added_information", "stop", "take_over"):
            self.assertEqual(value["categories"][category], {"count": None, "measured": "none"})
        self.store.approve_stage(run_id, "spec")
        value = self.show(run_id)
        self.assertEqual(value["categories"]["planned_approval"], {"count": 1, "measured": "partial"})
        self.assertEqual(value["categories"]["stop"], {"count": None, "measured": "partial"})

    def test_failed_write_keeps_the_approval_and_shows_the_gap(self):
        run_id = self.approved_spec(test_workflow.FixtureAgents())
        with patch.object(interventions, "_save", side_effect=sqlite3.OperationalError("disk full")):
            code, value, _stderr = self.cli("approval", "approve", "--run", run_id, "--stage", "spec")
        self.assertEqual((code, value["result"]["approval_status"]), (0, "approved"))
        value = self.show(run_id)
        self.assertEqual(value["categories"]["planned_approval"], {"count": None, "measured": "partial"})
        self.assertEqual(value["unmeasured"], [{"category": "planned_approval", "operation": "stage_approval",
                                                "reason": "completed_without_record", "stage": "spec",
                                                "gate": "operator"}])
        with patch.object(interventions, "_save", side_effect=sqlite3.OperationalError("disk full")):
            code, _value, stderr = self.cli("interventions", "stop", "--run", run_id)
        self.assertEqual((code, json.loads(stderr)["reason_code"]), (1, "record_not_saved"))

    def test_foreign_or_approval_like_rows_neither_count_nor_approve(self):
        run_id = self.approved_spec(test_workflow.FixtureAgents())
        state = self.store.load(run_id)
        entry = state["stages"]["spec"]["history"][0]
        evidence = {"artifact_sha256": entry["artifact_sha256"], "review_sha256": entry["review_sha256"],
                    "gates": ["operator"]}
        forged = interventions._record(state, "stage_approval", "spec", evidence)
        foreign = interventions._record({**state, "run_id": "f" * 32}, "run_stop", "spec", {"position_sha256": "a" * 64, "history_sha256": interventions.digest(state["stages"]["spec"]["history"])})
        stops = [interventions._record(state, "run_stop", "spec", {"position_sha256": digit * 64, "history_sha256": interventions.digest(state["stages"]["spec"]["history"])}) for digit in "123"]
        extra = interventions._record(state, "run_stop", "spec", {"position_sha256": "4" * 64, "history_sha256": "4" * 64, "approved_at_ms": 1})
        rows = [forged, foreign, {**stops[0], "note": MARKER}, {**stops[1], "run_id": "f" * 32},
                {**stops[2], "id": "5" * 64}, extra]
        with closing(self.store._connect(run_id)) as db, db:
            for row in rows:
                db.execute("INSERT INTO human_interventions VALUES (?, ?)", (row["id"], json.dumps(row)))
        value = self.show(run_id)
        self.assertEqual((value["records"], value["invalid_records"]), ([], 6))
        self.assertEqual(value["categories"]["planned_approval"], {"count": None, "measured": "partial"})
        self.assertNotIn(MARKER, json.dumps(value))
        self.assertEqual(Store.operator_approval_status(self.store.load(run_id), "spec"), "pending")
        with self.assertRaises(StateError):
            self.base.factory.run_stage(run_id, "implement")

    def test_unreadable_intake_evidence_is_a_gap(self):
        run_id = self.base.factory.new_run()
        path = issue_intake.IssueIntakeStore(self.base.repo.state_dir).path
        path.write_bytes(b"not a database, " * 100)
        value = self.show(run_id)
        self.assertEqual(value["categories"]["stop"], {"count": None, "measured": "partial"})
        self.assertEqual(value["categories"]["take_over"], {"count": 0, "measured": "full"})

    def test_every_terminal_confirmation_is_recorded_or_named_as_not_observed(self):
        """A new confirmed command must be added here, and either recorded or named in ``not_observed``."""
        recorded = {"interventions", "queue", "clarify", "issue-release", "approval", "expectations"}
        not_observed = {"domain": "domain_knowledge_approval", "codekb": "codekb_save",
                        "improvement": "improvement_candidate_decision",
                        "scaffold": "starter_file_creation",
                        **dict.fromkeys(("start", "stage", "delivery"), "pull_request_publication")}
        command, found = None, set()
        source = Path(cli.__file__).read_text(encoding="utf-8").split("confirm_human = ", 1)[1]
        for line in source.splitlines()[1:]:
            if match := re.search(r'args\.command == "([a-z-]+)"', line):
                command = match[1]
            if "confirm_human" in line:
                found.add("improvement" if "improvements.run" in line else command)
        self.assertEqual(found, recorded | set(not_observed))
        self.assertLessEqual(set(not_observed.values()), set(self.show(self.base.factory.new_run())["not_observed"]))

    def test_position_of_a_run_without_expectations_keeps_its_id(self):
        state = {"run_id": "1" * 32, "revision": "2" * 40, "issue_sha256": None,
                 "stages": {"analyze": {"status": "pending", "history": []}}}
        # Saved stops and retrospectives refer to this ID.
        self.assertEqual(interventions.position_sha256(state),
                         "52bfffee29726e894d378716b6032b3d0f80c282a8f661cc49f079853c35e9c6")

    def test_repeated_approval_does_not_move_a_recorded_stop(self):
        run_id = self.approved_spec(test_workflow.FixtureAgents())
        approve = ("approval", "approve", "--run", run_id, "--stage", "spec")
        self.assertEqual(self.cli(*approve)[0], 0)
        self.assertTrue(self.cli("interventions", "stop", "--run", run_id)[1]["created"])
        first = self.store.load(run_id)
        later = first["operator_approvals"]["spec"]["approved_at_ms"] / 1_000 + 60
        with patch("factory.state.time.time", return_value=later):
            self.assertEqual(self.cli(*approve)[0], 0)
        self.assertNotEqual(self.store.load(run_id), first)
        code, value, stderr = self.cli("retrospective", "create", "--run", run_id)
        self.assertEqual((code, value["retrospective"]["end_point"]["outcome"]), (0, "stopped_by_person"), stderr)
        self.assertFalse(self.cli("interventions", "stop", "--run", run_id)[1]["created"])
        self.assertEqual(self.counts(self.show(run_id))["stop"], (1, "full"))

    def test_position_changes_with_every_approval_but_not_with_its_time(self):
        state = self.store.load(self.base.factory.new_run())
        approval = {"stage": "implement", "artifact_sha256": "a" * 64, "approved_at_ms": 1}
        for key in ("operator_approvals", "risk_approvals"):
            with self.subTest(key):
                def position(value):
                    return interventions.position_sha256({**state, key: value})

                self.assertEqual(position({"implement": approval}),
                                 position({"implement": {**approval, "approved_at_ms": 2}}))
                self.assertEqual(3, len({position({}), position({"implement": approval}),
                                         position({"implement": {**approval, "artifact_sha256": "b" * 64}})}))

    def test_no_gate_reads_the_record(self):
        source = Path(state_module.__file__).read_text(encoding="utf-8")
        calls = {line.split("interventions.")[1].split("(")[0] for line in source.splitlines() if "interventions." in line}
        self.assertEqual(calls, {"create_table", "note", "note_retry"})


if __name__ == "__main__":
    unittest.main()
