import contextlib
import copy
import io
import json
import time
import unittest
from unittest.mock import patch

import test_conditions
import test_workflow
from factory import cli, delivery, expectations, interventions, preview, workflow
from factory.state import StateError, Store
from factory.workflow import Factory, WorkflowError
from test_workflow import stops_at_a_block


_BASIS = "private-basis-canary-7c1e"
_METHOD = "private-method-canary-8d2f"
_INPUT = "private-order-canary-9e3a"
_VALUE = "cancelled-canary-a4b5"
_CANARIES = (_BASIS, _METHOD, _INPUT, _VALUE)

GOOD_ORDERS = (
    "import json\n\n\ndef cancel(path, order):\n    data = json.loads(path.read_text())\n"
    f"    data[order] = '{_VALUE}'\n    path.write_text(json.dumps(data))\n    return 'accepted'\n"
)
# Reports success but leaves the stored order active.
RESPONSE_ONLY_ORDERS = "def cancel(path, order):\n    return 'accepted'\n"

# The verifier owns the store and reads it itself, apart from the candidate's response.
SCRIPT = f"""\
import json, pathlib, runpy, sys, tempfile
candidate = runpy.run_path(sys.argv[1])
with tempfile.TemporaryDirectory() as folder:
    store = pathlib.Path(folder) / "orders.json"
    store.write_text(json.dumps({{"{_INPUT}": "active"}}))
    values = {{"response": candidate["cancel"](store, "{_INPUT}")}}
    if OBSERVE:
        values["independent"] = json.loads(store.read_text())["{_INPUT}"]
print("noise", values)
print("factory-observed:" + json.dumps(values))
"""


def expectation(**changes):
    return {
        "specification_version": "orders-1",
        "requirement_id": "REQ-001",
        "basis_reference": _BASIS,
        "observation_method": _METHOD,
        "expected": {"response": "accepted", "independent": _VALUE},
        **changes,
    }


def scenario_value(record=None, *, observe=True):
    check = {
        "id": "cancel-order",
        "category": "acceptance",
        "description": f"Cancel {_INPUT}.",
        "file": "cancel.py",
        "argv": ["python3", "-I", "/factory-holdout/cancel.py", "/workspace/orders.py"],
    }
    if record is not None:
        check["independent_expectation"] = record
    return {
        "schema_version": 1,
        "files": [{"path": "cancel.py", "content": SCRIPT.replace("OBSERVE", str(observe))}],
        "checks": [check],
    }


def orders_recipe():
    value = test_workflow.recipe()
    value["checks"][1]["regression_paths"] = ["index.html", "orders.py"]
    return value


class ExpectationCase(test_conditions.LocalRunCase):
    source = {"orders.py": "def cancel(path, order):\n    return 'unsupported'\n"}

    def setUp(self):
        super().setUp()
        self.git("remote", "add", "origin", "https://github.com/example/project.git")
        self.scenario_path = self.root / "scenario.json"
        self.shown = []

    def write_scenario(self, value):
        self.scenario_path.write_text(json.dumps(value), encoding="utf-8")
        return delivery.load_holdout_scenario(self.scenario_path, self.repo.root)

    def factory_for(self, content=GOOD_ORDERS, scenario=None):
        agents = test_conditions.RecordAgents(content, path="orders.py", check_id="review-heading")
        return Factory(self.repo, agents, orders_recipe(), holdout_scenario=scenario)

    def cli(self, factory, *arguments, confirm=None):
        def confirmer(action, details=None):
            self.shown.append((action, details))
            if confirm is not None:
                raise confirm

        output, error = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            args = cli.build_parser().parse_args(list(arguments))
            code = cli._dispatch(args, lambda *_a, **_k: factory, confirmer)
        return code, output.getvalue(), error.getvalue()

    def approve(self, factory, run_id, **options):
        return self.cli(
            factory, "expectations", "approve", "--repo", str(self.repo.root), "--run", run_id,
            "--holdout-scenario", str(self.scenario_path), **options,
        )

    def approved_run(self, content=GOOD_ORDERS, value=None):
        scenario = self.write_scenario(value or scenario_value(expectation()))
        factory = self.factory_for(content, scenario)
        run_id = self.run_through(factory, "spec")
        self.assertEqual(self.approve(factory, run_id)[0], 0)
        self.run_through(factory, "implement", run_id)
        return factory, run_id

    def shown_status(self, factory, run_id):
        return cli._safe_status(factory.status(run_id))["independent_expectations"]


class IndependentExpectationTests(ExpectationCase):
    def test_correct_candidate_matches_response_and_stored_state(self):
        factory, run_id = self.approved_run()
        self.run_through(factory, "report", run_id)
        value = self.shown_status(factory, run_id)
        self.assertEqual(value["approval"], "approved")
        self.assertEqual(value["stage"], "verify")
        self.assertEqual(
            value["checks"],
            [{
                "check_id": "cancel-order", "state": "confirmed", "reason": None,
                "response": "match", "independent": "match",
            }],
        )
        receipt = delivery.create_receipt(
            self.repo, factory.store, run_id, scenario_sha256=factory._holdout_scenario["sha256"]
        )
        self.assertEqual(delivery.verify_receipt(receipt), receipt)
        self.assertEqual(
            receipt["independent_expectations"]["checks"],
            [{"check_id": "cancel-order", "requirement_id": "REQ-001", "state": "confirmed"}],
        )
        tampered = copy.deepcopy(receipt)
        tampered["independent_expectations"]["checks"][0]["state"] = "insufficient"
        tampered.pop("receipt_sha256")
        tampered["receipt_sha256"] = delivery.canonical_sha256(tampered)
        with self.assertRaisesRegex(delivery.DeliveryError, "independent expectation"):
            delivery.verify_receipt(tampered)
        self.assertIn(
            "External scenario checks: confirmed 1", factory.store.get_artifact(run_id, "report")["markdown"]
        )
        self.assertIn("does not tamper with the check", factory.store.get_artifact(run_id, "report")["markdown"])
        self.assertEqual(value["confirmed_assumes"], "candidate_does_not_tamper_with_check")

    def test_successful_response_with_active_stored_order_fails(self):
        factory, run_id = self.approved_run(RESPONSE_ONLY_ORDERS)
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "preview")
        self.assertEqual(factory.store.load(run_id)["stages"]["preview"]["status"], "blocked")
        value = self.shown_status(factory, run_id)
        self.assertEqual(
            value["checks"],
            [{
                "check_id": "cancel-order", "state": "mismatch", "reason": None,
                "response": "match", "independent": "mismatch",
            }],
        )

    def test_unavailable_observation_is_insufficient_and_blocks_the_path(self):
        factory, run_id = self.approved_run(value=scenario_value(expectation(), observe=False))
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "preview")
        check = self.shown_status(factory, run_id)["checks"][0]
        self.assertEqual(
            (check["state"], check["reason"], check["response"], check["independent"]),
            ("insufficient", "independent_observation_unavailable", "match", "unavailable"),
        )
        with self.assertRaises(delivery.DeliveryError):
            delivery.create_receipt(
                self.repo, factory.store, run_id, scenario_sha256=factory._holdout_scenario["sha256"]
            )

    def test_changing_any_part_of_the_record_stops_the_old_approval(self):
        spec_only = self.factory_for(scenario=self.write_scenario(scenario_value(expectation())))
        waiting = self.run_through(spec_only, "spec")
        changes = {
            "basis": expectation(basis_reference="another basis"),
            "specification": expectation(specification_version="orders-2"),
            "expected": expectation(expected={"response": "accepted", "independent": "other"}),
            "method": expectation(observation_method="another method"),
        }
        for name, record in changes.items():
            with self.subTest(name=name):
                _factory, run_id = self.approved_run()
                changed = self.factory_for(scenario=self.write_scenario(scenario_value(record)))
                with self.assertRaisesRegex(StateError, "Operator scenario"):
                    changed.run_stage(run_id, "preview")
                self.assertEqual(changed.store.load(run_id)["stages"]["preview"]["status"], "failed")
                # The new content cannot be approved for a run that pinned the old one.
                code, _output, error = self.approve(changed, waiting)
                self.assertEqual(code, 1)
                self.assertIn("differs from the approved specification", error)

    def test_implementation_does_not_start_without_approval_and_can_still_be_approved(self):
        factory = self.factory_for(scenario=self.write_scenario(scenario_value(expectation())))
        run_id = self.run_through(factory, "spec")
        self.assertEqual(self.shown_status(factory, run_id)["approval"], "pending")
        with self.assertRaises(expectations.ExpectationError):
            factory.run_stage(run_id, "implement")
        self.assertEqual(factory.store.load(run_id)["stages"]["implement"]["attempts"], 0)
        self.assertFalse(any(call["stage"] == "implement" for call in factory.agents.calls))
        self.assertEqual(self.approve(factory, run_id)[0], 0)
        self.run_through(factory, "implement", run_id)

    def waiting_run(self):
        factory = self.factory_for(scenario=self.write_scenario(scenario_value(expectation())))
        return factory, self.run_through(factory, "spec")

    def review(self, factory, command, action, run_id):
        code, output, error = self.cli(factory, command, action, "--repo", str(self.repo.root), "--run", run_id)
        return code, json.loads(output or error)

    def test_approval_is_recorded_as_one_planned_approval(self):
        factory, run_id = self.waiting_run()

        def shown():
            return self.review(factory, "interventions", "show", run_id)[1]

        refused = cli.HumanConfirmationError("Human confirmation was not confirmed")
        self.assertEqual(self.approve(factory, run_id, confirm=refused)[0], 1)
        self.assertEqual(shown()["categories"]["planned_approval"], {"count": 0, "measured": "full"})
        for _ in range(2):  # The same expectations, approved again, are one operation.
            self.assertEqual(self.approve(factory, run_id)[0], 0)
            value = shown()
            self.assertEqual((value["categories"]["planned_approval"], value["invalid_records"], value["unmeasured"]),
                             ({"count": 1, "measured": "full"}, 0, []))
        record, saved = value["records"][0], factory.store.load(run_id)["expectation_approval"]
        self.assertEqual((record["operation"], record["stage"], record["attempt"], record["assurance"]),
                         ("expectation_approval", "spec", 1, "terminal_confirmed"))
        self.assertEqual(record["evidence"], {key: saved[key] for key in ("spec_review_sha256", "plan_sha256")})
        self.assertFalse(any(text in json.dumps(value) for text in _CANARIES))

        missing = {"category": "planned_approval", "operation": "expectation_approval",
                   "reason": "completed_without_record", "evidence_id": saved["plan_sha256"]}
        # A lost row, and a run from before the recording.
        for statement in ("DELETE FROM human_interventions WHERE id<>'measurement-start'",
                          "DROP TABLE human_interventions"):
            with contextlib.closing(factory.store._connect(run_id)) as db, db:
                db.execute(statement)
            value = shown()
            self.assertEqual(value["categories"]["planned_approval"], {"count": None, "measured": "partial"})
            self.assertEqual(value["unmeasured"], [missing])

    def test_repeated_approval_keeps_the_first_one_until_it_is_stale(self):
        factory, run_id = self.waiting_run()
        self.assertEqual(self.approve(factory, run_id)[0], 0)
        state = factory.store.load(run_id)
        first = state["expectation_approval"]
        later = first["approved_at_ms"] / 1_000 + 60
        with patch("factory.expectations.time.time", return_value=later):
            code, output, error = self.approve(factory, run_id)
            self.assertEqual((code, json.loads(output)["independent_expectations"]["approval"]), (0, "approved"), error)
            self.assertEqual(factory.store.load(run_id), state)
            # A new review of the specification makes the approval stale, and a new one replaces it.
            state["stages"]["spec"]["review_sha256"] = "a" * 64
            self.assertEqual(expectations.approval_status(state), "stale")
            expectations.approve(state, first["scenario_sha256"])
        self.assertEqual(state["expectation_approval"], {
            **first, "spec_review_sha256": "a" * 64, "approved_at_ms": int(later * 1_000)})
        self.run_through(factory, "implement", run_id)
        code, _output, error = self.approve(factory, run_id)
        self.assertEqual(code, 1)
        self.assertIn("Implementation already started", error)
        self.assertEqual(factory.store.load(run_id)["expectation_approval"], first)

    def test_failed_record_does_not_change_the_approval(self):
        factory, run_id = self.waiting_run()
        with patch("factory.interventions._save", side_effect=OSError("disk full")):
            self.assertEqual(self.approve(factory, run_id)[0], 0)
        self.assertEqual(self.shown_status(factory, run_id)["approval"], "approved")
        value = self.review(factory, "interventions", "show", run_id)[1]
        self.assertEqual(value["categories"]["planned_approval"], {"count": None, "measured": "partial"})
        self.run_through(factory, "implement", run_id)

    def test_record_of_other_expectations_is_not_counted(self):
        factory, run_id = self.waiting_run()
        self.assertEqual(self.approve(factory, run_id)[0], 0)
        state = factory.store.load(run_id)
        interventions.note(factory.store, state, "expectation_approval", {
            "spec_review_sha256": state["expectation_approval"]["spec_review_sha256"], "plan_sha256": "a" * 64}, "spec")
        value = self.review(factory, "interventions", "show", run_id)[1]
        self.assertEqual((value["categories"]["planned_approval"], value["invalid_records"]),
                         ({"count": 1, "measured": "partial"}, 1))

    def test_approval_after_a_stop_moves_the_end_point(self):
        factory, run_id = self.waiting_run()
        self.assertEqual(self.review(factory, "interventions", "stop", run_id)[0], 0)
        self.assertEqual(self.review(factory, "retrospective", "create", run_id)[0], 0)

        def current():
            listed = self.review(factory, "retrospective", "show", run_id)[1]["retrospectives"]
            return [item["is_current_end_point"] for item in listed]

        self.assertEqual(current(), [True])
        self.assertEqual(self.approve(factory, run_id)[0], 0)
        self.assertEqual(current(), [False])
        code, value = self.review(factory, "retrospective", "create", run_id)
        self.assertEqual((code, value["reason_code"]), (1, "run_has_not_ended"))
        # Approving the same expectations again is no further progress.
        state = factory.store.load(run_id)
        position = interventions.position_sha256(state)
        state["expectation_approval"]["approved_at_ms"] += 1
        self.assertEqual(interventions.position_sha256(state), position)

    def test_pending_approval_is_named_with_its_command(self):
        factory, run_id = self.waiting_run()
        command = f"factory expectations approve --repo <PATH> --run {run_id} --holdout-scenario"
        for recipe in (factory.recipe, None):  # Plain status needs no recipe.
            with patch.object(factory, "recipe", recipe):
                gate = cli._safe_status(factory.status(run_id))["stop_gate"]
            self.assertEqual((gate["stage"], gate["reason"]), ("implement", "expectation_approval_required"))
            self.assertIn(command, gate["next_action"])
        target = ("--repo", str(self.repo.root), "--run", run_id, "--allow-model-data")
        for arguments in (("stage", "implement", *target), ("start", *target, "--through", "implement")):
            with self.subTest(arguments[0]):
                code, _output, error = self.cli(factory, *arguments)
                value = json.loads(error.strip().splitlines()[-1])
                self.assertEqual((code, value["error"]), (1, "independent_expectations_blocked"))
                self.assertIn(command, value["next_action"])
        code, value = self.review(factory, "retrospective", "create", run_id)
        self.assertEqual((code, value["reason_code"]), (1, "run_waits_for_approval"))

        self.assertEqual(self.approve(factory, run_id)[0], 0)
        self.assertEqual(cli._safe_status(factory.status(run_id))["stop_gate"]["reason"], "stage_pending")

    def test_approval_needs_the_terminal_confirmation_and_shows_the_full_record(self):
        factory = self.factory_for(scenario=self.write_scenario(scenario_value(expectation())))
        run_id = self.run_through(factory, "spec")
        refused = cli.HumanConfirmationError("Human confirmation was not confirmed")
        code, output, error = self.approve(factory, run_id, confirm=refused)
        self.assertEqual((code, output), (1, ""))
        self.assertNotIn("expectation_approval", factory.store.load(run_id))
        for text in (_BASIS, _METHOD, _VALUE, "accepted", "orders-1", "REQ-001"):
            self.assertIn(text, self.shown[-1][1])
            if text in _CANARIES:
                self.assertNotIn(text, error)

    def test_record_made_after_implementation_started_is_never_independent(self):
        factory = self.factory_for(scenario=self.write_scenario(scenario_value(expectation())))
        run_id = self.run_through(factory, "spec")
        with patch.object(expectations, "require_approval"):
            self.run_through(factory, "implement", run_id)
        code, _output, error = self.approve(factory, run_id)
        self.assertEqual(code, 1)
        self.assertIn("Implementation already started", error)
        # A time given in the input is not part of the format and cannot fix the order.
        with self.assertRaises(delivery.DeliveryError):
            self.write_scenario(scenario_value(expectation(approved_at_ms=1_600_000_000_000)))
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "preview")
        self.assertEqual(self.shown_status(factory, run_id)["counts"]["confirmed"], 0)

    def test_approval_of_another_run_is_rejected(self):
        factory, run_id = self.approved_run()
        other = self.run_through(factory, "spec")
        foreign = factory.store.load(run_id)["expectation_approval"]
        state = factory.store.load(other)
        state["expectation_approval"] = foreign
        with contextlib.closing(factory.store._connect(other)) as db:
            Store._write_state(db, state)
            db.commit()
        with self.assertRaisesRegex(StateError, "expectation approval is invalid"):
            factory.store.load(other)

    def test_evidence_of_another_candidate_run_or_approval_does_not_pass(self):
        factory, run_id = self.approved_run()
        self.run_through(factory, "preview", run_id)
        state = factory.store.load(run_id)
        pinned = state["stages"]["preview"]["artifact"]
        identity = {"commit": pinned["commit"], "snapshot_digest": pinned["snapshot_digest"]}
        evidence = pinned["expectation_evidence"]
        self.assertTrue(expectations.passes(evidence, state, **identity))
        for field in ("run_id", "approval_sha256", "candidate_commit", "snapshot_digest"):
            with self.subTest(field=field):
                changed = {**evidence, field: "0" * len(evidence[field])}
                self.assertFalse(expectations.passes(changed, state, **identity))
        self.assertFalse(expectations.passes(None, state, **identity))
        for field in ("spec_artifact_sha256", "plan_sha256", "scenario_sha256", "spec_review_sha256"):
            with self.subTest(field=field):
                changed_state = copy.deepcopy(state)
                changed_state["expectation_approval"][field] = "0" * 64
                self.assertEqual(expectations.approval_status(changed_state), "stale")
                with self.assertRaises(expectations.ExpectationError):
                    expectations.require_approval(changed_state)

    fitted = scenario_value(expectation(expected={"response": "accepted", "independent": "active"}))

    def assert_not_promoted(self, reason="candidate_predates_expectation", content=RESPONSE_ONLY_ORDERS):
        time.sleep(0.01)
        factory, run_id = self.approved_run(content, self.fitted)
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "preview")
        check = self.shown_status(factory, run_id)["checks"][0]
        self.assertEqual((check["state"], check["reason"]), ("insufficient", reason))

    def blocked_implementation(self, summary="Different words for the same edits."):
        factory = self.factory_for(RESPONSE_ONLY_ORDERS)
        run_id = self.run_through(factory, "spec")
        factory.agents.block_once.add("implement")
        original = factory.agents.respond

        def respond(stage, role, *arguments):
            response, metadata = original(stage, role, *arguments)
            if (stage, role) == ("implement", "worker"):
                response["summary"] = summary
            return response, metadata

        factory.agents.respond = respond
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement")
        entry = factory.store.load(run_id)["stages"]["implement"]["history"][-1]
        self.assertEqual(entry["status"], "blocked")
        self.assertRegex(entry["candidate_edit_sha256"], r"\A[0-9a-f]{64}\Z")
        return factory, run_id

    def forget_edit_digest(self, factory, run_id):
        """Make a saved run look like one from a version that kept no edit digest."""
        state = factory.store.load(run_id)
        for entry in state["stages"]["implement"]["history"]:
            entry.pop("candidate_edit_sha256")
        with contextlib.closing(factory.store._connect(run_id)) as db:
            Store._write_state(db, state)
            db.commit()

    def test_same_edits_on_a_moved_base_are_not_promoted(self):
        for change in (None, "other.txt"):
            with self.subTest(change=change):
                self.run_through(self.factory_for(RESPONSE_ONLY_ORDERS), "implement")
                if change:
                    (self.repo_root / change).write_text("other\n", encoding="utf-8")
                    self.git("add", change)
                self.git("commit", "--allow-empty", "-m", "move the base")
                self.repo = workflow.Repository(self.repo_root)
                self.assert_not_promoted()

    def test_other_edits_with_the_same_resulting_tree_are_not_promoted(self):
        self.run_through(self.factory_for(RESPONSE_ONLY_ORDERS), "preview")
        time.sleep(0.01)
        factory, run_id = self.approved_run(RESPONSE_ONLY_ORDERS, self.fitted)
        state = factory.store.load(run_id)
        first = next(p.name for p in factory.store.runs_dir.iterdir() if p.name != run_id)
        pinned = factory.store.get_artifact(first, "preview")
        # Only the edits differ: this happens when the base already contains a part of them.
        state["stages"]["implement"]["artifact"]["edit_digest"] = "0" * 64
        state["stages"]["implement"]["history"][-1]["artifact_stable_sha256"] = "0" * 64
        unrelated = {"tree": "1" * 40, "snapshot_digest": "2" * 64}
        self.assertIsNone(expectations.earlier_candidate(factory.store, state, **unrelated))
        for field in unrelated:
            with self.subTest(field=field):
                self.assertEqual(
                    expectations.earlier_candidate(factory.store, state, **{**unrelated, field: pinned[field]}),
                    "candidate_predates_expectation",
                )

    @stops_at_a_block
    def test_blocked_earlier_edits_with_another_summary_are_not_promoted(self):
        self.blocked_implementation()
        self.assert_not_promoted()

    @stops_at_a_block
    def test_failed_earlier_edits_are_not_promoted(self):
        factory, run_id = self.blocked_implementation()
        # The next attempt has no retry reason, so it fails before its review.
        factory.agents.respond = type(factory.agents).respond.__get__(factory.agents)
        factory.agents.content = GOOD_ORDERS
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "implement")
        entry = factory.store.load(run_id)["stages"]["implement"]["history"][-1]
        self.assertEqual(entry["status"], "failed")
        time.sleep(0.01)
        later, later_id = self.approved_run(GOOD_ORDERS)
        with self.assertRaises(StateError):
            later.run_stage(later_id, "preview")
        self.assertEqual(
            self.shown_status(later, later_id)["checks"][0]["reason"], "candidate_predates_expectation"
        )

    @stops_at_a_block
    def test_old_blocked_candidate_without_an_edit_digest_is_not_comparable(self):
        factory, run_id = self.blocked_implementation()
        self.forget_edit_digest(factory, run_id)
        self.assert_not_promoted("earlier_candidate_not_comparable")

    def test_old_passed_candidate_is_compared_by_its_artifact(self):
        factory = self.factory_for(GOOD_ORDERS)
        self.forget_edit_digest(factory, self.run_through(factory, "implement"))
        time.sleep(0.01)
        # Other edits than the old candidate's: the old run does not get in the way.
        later, run_id = self.approved_run(GOOD_ORDERS + "\n# other\n")
        self.run_through(later, "preview", run_id)
        factory = self.factory_for(RESPONSE_ONLY_ORDERS)
        self.forget_edit_digest(factory, self.run_through(factory, "implement"))
        self.assert_not_promoted()

    def test_injected_and_unterminated_candidate_output_is_never_confirmed(self):
        forged = json.dumps({"response": "accepted", "independent": _VALUE})
        for tail in ("\\n", "\\nx"):
            with self.subTest(tail=tail):
                content = f"import sys\nsys.stdout.write('factory-observed:{forged}{tail}')\n" + RESPONSE_ONLY_ORDERS
                factory, run_id = self.approved_run(content)
                with self.assertRaises(StateError):
                    factory.run_stage(run_id, "preview")
                check = self.shown_status(factory, run_id)["checks"][0]
                self.assertEqual((check["state"], check["independent"]), ("insufficient", "unavailable"))

    def assert_assumption_stated(self, value, stated=False):
        """Every `confirmed` must sit inside a record that names its assumption."""
        if isinstance(value, dict):
            stated = stated or value.get("confirmed_assumes") == "candidate_does_not_tamper_with_check"
            for item in value.values():
                self.assert_assumption_stated(item, stated)
        elif isinstance(value, list):
            for item in value:
                self.assert_assumption_stated(item, stated)
        elif value == "confirmed":
            self.assertTrue(stated)

    def test_every_output_that_says_confirmed_names_its_assumption(self):
        factory, run_id = self.approved_run()
        self.run_through(factory, "report", run_id)
        digest = factory._holdout_scenario["sha256"]
        receipt = delivery.create_receipt(self.repo, factory.store, run_id, scenario_sha256=digest)
        path = self.root / "receipt.json"
        path.write_text(json.dumps(receipt), encoding="utf-8")
        code, output, _error = self.cli(
            factory, "delivery", "verify", "--repo", str(self.repo.root), "--run", run_id,
            "--receipt", str(path), "--holdout-scenario", str(self.scenario_path),
        )
        verified = json.loads(output)
        self.assertEqual((code, verified["independent_expectations"]), (0, "confirmed"))
        status = cli._safe_status(factory.status(run_id))
        for name, value in {
            "receipt": receipt, "verify": verified, "status": status, "state": factory.store.load(run_id),
        }.items():
            with self.subTest(name=name):
                self.assertIn('"confirmed"', json.dumps(value))
                self.assert_assumption_stated(value)
        for changed in (None, "nothing"):
            with self.subTest(changed=changed):
                forged = copy.deepcopy(receipt)
                forged["independent_expectations"]["confirmed_assumes"] = changed
                if changed is None:
                    forged["independent_expectations"].pop("confirmed_assumes")
                forged.pop("receipt_sha256")
                forged["receipt_sha256"] = delivery.canonical_sha256(forged)
                with self.assertRaisesRegex(delivery.DeliveryError, "independent expectation"):
                    delivery.verify_receipt(forged)

    @stops_at_a_block
    def test_approval_warns_when_an_earlier_candidate_already_rules_out_confirmation(self):
        scenario = self.write_scenario(self.fitted)
        factory = self.factory_for(RESPONSE_ONLY_ORDERS, scenario)
        run_id = self.run_through(factory, "spec")
        code, output, _error = self.approve(factory, run_id)
        self.assertEqual((code, json.loads(output)["cannot_be_confirmed"]), (0, None))
        self.assertNotIn("WARNING", self.shown[-1][1])

        self.forget_edit_digest(*self.blocked_implementation())
        run_id = self.run_through(factory, "spec")
        code, output, _error = self.approve(factory, run_id)
        self.assertEqual(
            (code, json.loads(output)["cannot_be_confirmed"]), (0, "earlier_candidate_not_comparable")
        )
        self.assertIn("WARNING: this run cannot be confirmed", self.shown[-1][1])
        self.assertIn(_BASIS, self.shown[-1][1])
        self.run_through(factory, "implement", run_id)
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "preview")
        self.assertEqual(
            self.shown_status(factory, run_id)["checks"][0]["reason"], "earlier_candidate_not_comparable"
        )

    def test_receipt_uses_the_verification_evidence(self):
        factory, run_id = self.approved_run()
        self.run_through(factory, "verify", run_id)
        original = factory.store.get_artifact

        def changed(identifier, stage):
            artifact = copy.deepcopy(original(identifier, stage))
            if stage == "verify":
                artifact["expectation_evidence"]["checks"][0].update(state="mismatch", independent="mismatch")
            return artifact

        arguments = (self.repo, factory.store, run_id)
        digest = factory._holdout_scenario["sha256"]
        delivery.create_receipt(*arguments, scenario_sha256=digest)
        with patch.object(factory.store, "get_artifact", changed):
            with self.assertRaisesRegex(delivery.DeliveryError, "ndependent expectation"):
                delivery.create_receipt(*arguments, scenario_sha256=digest)

    def test_same_candidate_with_expectations_replaced_later_is_not_promoted(self):
        # The candidate exists first; the expectations are then written to fit it.
        self.run_through(self.factory_for(RESPONSE_ONLY_ORDERS), "implement")
        self.assert_not_promoted()

    def test_repeating_a_run_with_the_same_prior_expectations_is_allowed(self):
        self.approved_run()
        time.sleep(0.01)
        factory, run_id = self.approved_run()
        self.run_through(factory, "preview", run_id)
        self.assertEqual(self.shown_status(factory, run_id)["counts"]["confirmed"], 1)

    def test_old_scenario_run_and_receipt_keep_working_and_show_unverified(self):
        script = scenario_value()
        scenario = self.write_scenario(script)
        self.assertNotIn("independent_expectation", scenario["checks"][0])
        # Digest of the previous normalized form.
        unsigned = {
            "schema_version": 1,
            "files": script["files"],
            "checks": [{**script["checks"][0], "timeout_seconds": 30.0}],
        }
        self.assertEqual(scenario["sha256"], delivery.canonical_sha256(unsigned))
        factory = self.factory_for(scenario=scenario)
        run_id = self.run_through(factory, "report")
        state = factory.store.load(run_id)
        self.assertNotIn("expectation_approval", state)
        for stage in ("preview", "verify"):
            self.assertNotIn("expectation_evidence", state["stages"][stage]["artifact"])
        markdown = state["stages"]["report"]["artifact"]["markdown"]
        self.assertNotIn("Independent expectations", markdown)
        self.assertNotIn("Condition evidence", markdown)
        value = self.shown_status(factory, run_id)
        self.assertEqual(value["approval"], "not_required")
        self.assertEqual(
            value["checks"],
            [{"check_id": "cancel-order", "state": "unverified", "reason": "no_expectation_record"}],
        )
        receipt = delivery.create_receipt(self.repo, factory.store, run_id, scenario_sha256=scenario["sha256"])
        self.assertNotIn("independent_expectations", receipt)
        path = self.root / "receipt.json"
        path.write_text(json.dumps(receipt), encoding="utf-8")
        code, output, _error = self.cli(
            factory, "delivery", "verify", "--repo", str(self.repo.root), "--run", run_id,
            "--receipt", str(path), "--holdout-scenario", str(self.scenario_path),
        )
        self.assertEqual((code, json.loads(output)["independent_expectations"]), (0, "unverified"))

    def test_run_without_a_scenario_shows_the_reason(self):
        factory = self.factory_for()
        run_id = self.run_through(factory, "spec")
        value = self.shown_status(factory, run_id)
        self.assertEqual((value["reason"], value["checks"]), ("no_operator_scenario", []))

    def test_private_text_stays_out_of_models_state_report_receipt_and_errors(self):
        for content, last in ((GOOD_ORDERS.replace(_VALUE, "done"), "preview"), (GOOD_ORDERS, "report")):
            # The correct candidate has to contain the expected value itself.
            private = [item for item in _CANARIES if item != _VALUE or last == "preview"]
            factory, run_id = self.approved_run(content)
            failure = ""
            try:
                self.run_through(factory, last, run_id)
            except StateError as exc:
                failure = str(exc)
            self.assertEqual(bool(failure), last == "preview")
            exposed = {
                "models": json.dumps(factory.agents.calls),
                "state": json.dumps(factory.store.load(run_id)),
                "status": json.dumps(cli._safe_status(factory.status(run_id))),
                "error": failure,
            }
            if last == "report":
                exposed["report"] = factory.store.get_artifact(run_id, "report")["markdown"]
                exposed["receipt"] = json.dumps(delivery.create_receipt(
                    self.repo, factory.store, run_id, scenario_sha256=factory._holdout_scenario["sha256"]
                ))
                self.assertNotIn("cancel-order", exposed["report"] + exposed["models"])
            for name, text in exposed.items():
                for canary in private:
                    with self.subTest(last=last, name=name, canary=canary):
                        self.assertNotIn(canary, text)

    def test_passing_script_without_evidence_does_not_pass_either_stage(self):
        class Silent(test_conditions.LocalDeployment):
            def run_holdout_checks(self, checks):
                results = super().run_holdout_checks(checks)
                for item in results:
                    item.pop("independent_expectation")
                return results

        for stage in ("preview", "verify"):
            with self.subTest(stage=stage):
                factory, run_id = self.approved_run()
                if stage == "verify":
                    factory.run_stage(run_id, "preview")
                with patch("factory.workflow.preview.deployment", Silent):
                    with self.assertRaises(StateError):
                        factory.run_stage(run_id, stage)
                self.assertEqual(factory.store.load(run_id)["stages"][stage]["status"], "blocked")
                check = self.shown_status(factory, run_id)["checks"][0]
                self.assertEqual(check["state"], "insufficient")

    def test_preview_with_a_failed_check_is_reviewed_again_only_after_its_result_changes(self):
        class Silent(test_conditions.LocalDeployment):
            def run_holdout_checks(self, checks):
                results = super().run_holdout_checks(checks)
                for item in results:
                    item.pop("independent_expectation")
                return results

        factory, run_id = self.approved_run()

        def reviews():
            return len([
                call for call in factory.agents.calls
                if (call["stage"], call["role"]) == ("preview", "reviewer")
            ])

        real_time = time.time
        with patch("factory.workflow.preview.deployment", Silent):
            with self.assertRaises(StateError):
                factory.run_stage(run_id, "preview")
            shown = cli._safe_status(factory.status(run_id))
            action = shown["stop_gate"]["next_action"]
            self.assertIn("environment_recovered", action)
            self.assertIn("unchanged result is refused", action)
            self.assertEqual(cli._safe_status(shown)["stop_gate"], shown["stop_gate"])
            self.assertEqual(reviews(), 1)
            with patch("time.time", lambda: real_time() + 3_600):
                with self.assertRaisesRegex(StateError, "already blocked"):
                    factory.run_stage(run_id, "preview", retry_reason="environment_recovered")
            self.assertEqual(reviews(), 1)
        with patch("time.time", lambda: real_time() + 7_200):
            factory.run_stage(run_id, "preview", retry_reason="environment_recovered")
        self.assertEqual(reviews(), 2)

    def test_unknown_requirement_stops_the_specification(self):
        record = expectation(requirement_id="REQ-404")
        factory = self.factory_for(scenario=self.write_scenario(scenario_value(record)))
        run_id = self.run_through(factory, "requirements")
        with self.assertRaisesRegex(StateError, "requirement that is not approved"):
            factory.run_stage(run_id, "spec")

    def test_serve_repeats_the_independent_judgement(self):
        factory, run_id = self.approved_run()
        self.run_through(factory, "verify", run_id)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(factory.serve(run_id)["status"], "stopped")
            with patch.object(expectations, "judge", return_value={"response": "match", "independent": "unavailable"}):
                with self.assertRaisesRegex(WorkflowError, "scenario failed"):
                    factory.serve(run_id)


class ExpectationFormatTests(unittest.TestCase):
    def test_incomplete_records_are_rejected_without_private_text(self):
        bad = [
            None, "text", {}, expectation(expected={"response": "ok"}), expectation(basis_reference=""),
            expectation(observation_method="a\nb"), expectation(requirement_id="other"),
            expectation(expected={"response": "ok", "independent": 1}), {**expectation(), "extra": _VALUE},
        ]
        for value in bad:
            with self.subTest(value=str(value)[:40]):
                with self.assertRaises(expectations.ExpectationError) as caught:
                    expectations.normalize(value)
                for canary in _CANARIES:
                    self.assertNotIn(canary, str(caught.exception))

    def test_only_one_exact_marker_line_supplies_values(self):
        expected = {"response": "ok", "independent": "done"}
        good = 'factory-observed:{"response":"ok","independent":"done"}\n'
        self.assertTrue(expectations.confirmed(expectations.judge("noise\n" + good, expected)))
        self.assertEqual(
            expectations.judge('factory-observed:{"response":"ok"}\n', expected),
            {"response": "match", "independent": "unavailable"},
        )
        for output in (
            None, "", good + good, " " + good, good + "x" + good, "x" + good, good + "factory-observed:", "factory-observed:{", "factory-observed:[]x", "factory-observed:[[1]]",
            'factory-observed:{"independent":"no","independent":"done","response":"ok"}',
            'factory-observed:{"response":"ok","independent":"done","extra":"x"}',
        ):
            with self.subTest(output=output):
                self.assertFalse(expectations.confirmed(expectations.judge(output, expected)))

    def test_expected_values_never_reach_the_container_command(self):
        scenario = {"sha256": "0" * 64, "checks": [{
            "id": "cancel-order", "category": "acceptance", "description": "x", "file": "cancel.py",
            "argv": ["python3", "-I", "/factory-holdout/cancel.py"], "timeout_seconds": 5.0,
            "independent_expectation": expectation(),
        }]}
        command = delivery.holdout_commands(scenario)[0]
        self.assertEqual(command["independent_expectation"], {"response": "accepted", "independent": _VALUE})
        self.assertNotIn(_VALUE, json.dumps(command["argv"]))
        with self.assertRaises(preview.PreviewError):
            preview.normalize_recipe({**orders_recipe(), "checks": [command]})


if __name__ == "__main__":
    unittest.main()
