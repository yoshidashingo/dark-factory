import contextlib
import io
import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import test_clarification
import test_risk_approval
import test_workflow
from factory import cli, interventions, issue_intake, queue_dispatch, state as state_module
from factory.agents import AgentTimeoutError
from factory.state import StateError, Store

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
                "verdict": "BLOCK", "evidence": ["no"], "session_id": "r", "checks": [],
                "feedback_ids": ["F-001"], "reason_code": "requirement_mismatch"})
        with self.assertRaises((StateError, KeyboardInterrupt)):
            self.store.run_stage(run_id, "analyze", produce, lambda *_: None, retry_reason=retry_reason)
        return run_id

    def test_retry_reason_lost_before_a_candidate_is_a_gap(self):
        for error in (AgentTimeoutError("t"), KeyboardInterrupt()):
            with self.subTest(type(error).__name__):
                run_id = self.blocked_then(Mock(side_effect=error))
                value = self.show(run_id)
                for category in ("correction", "added_information"):
                    self.assertEqual(value["categories"][category], {"count": None, "measured": "partial"})
                    self.assertIn({"category": category, "operation": "retry", "stage": "analyze", "attempt": 2,
                                   "reason": "retry_reason_not_saved"}, value["unmeasured"])
                with closing(self.store._connect(run_id)) as db, db:
                    db.execute("DROP TABLE human_interventions")
                self.assertEqual(self.show(run_id)["categories"]["correction"], {"count": None, "measured": "partial"})

    def test_retry_undone_by_a_question_is_a_gap(self):
        run_id = self.blocked_then(Mock(side_effect=AgentTimeoutError("t")))
        state = self.store.load(run_id)
        history = [dict(state["stages"]["analyze"]["history"][0])]
        state["stages"]["analyze"].update(history=[], attempts=0, status="pending")
        state["stages"]["requirements"].update(history=history, attempts=1, status="blocked")
        self.assertEqual(interventions.summary(self.store, state)["categories"]["correction"],
                         {"count": 0, "measured": "full"})
        state["clarification"] = {"status": "pending", "question": {"id": "q-" + "1" * 24}, "answers": []}
        self.assertEqual(interventions.summary(self.store, state)["categories"]["correction"],
                         {"count": None, "measured": "partial"})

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

    def test_no_gate_reads_the_record(self):
        source = Path(state_module.__file__).read_text(encoding="utf-8")
        calls = {line.split("interventions.")[1].split("(")[0] for line in source.splitlines() if "interventions." in line}
        self.assertEqual(calls, {"create_table", "note"})


if __name__ == "__main__":
    unittest.main()
