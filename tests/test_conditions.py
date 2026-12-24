import copy
import contextlib
import json
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_workflow
from factory import cli, conditions, workflow
from factory.preview import PreviewDeployment, PreviewError, normalize_recipe
from factory.state import STAGES, StateError
from factory.workflow import Factory


_ARGV_CANARY = "private-argv-canary-1f0c"
_INPUT_CANARY = "private-input-canary-2e9d"
_VALUE_CANARY = "private-value-canary-3d8b"
_CANARIES = (_ARGV_CANARY, _INPUT_CANARY, _VALUE_CANARY)

GOOD_RECORDS = (
    "def fetch(store, key):\n    return store[key]\n\n\n"
    "def delete(store, key, role):\n    if role != 'admin':\n        return 'denied'\n"
    "    del store[key]\n    return 'deleted'\n"
)
# Answers "denied" but loses the record.
LEAKY_RECORDS = GOOD_RECORDS.replace(
    "        return 'denied'\n", "        store.pop(key)\n        return 'denied'\n"
)


def condition(identifier, then):
    return {
        "id": identifier,
        "given": "One stored record and a caller without permission.",
        "when": "The caller deletes the record.",
        "observe": f"Result of {identifier}",
        "then": then,
    }


FETCH = {
    "id": "fetch-ok",
    "given": "One stored record.",
    "when": "The caller fetches the record.",
    "observe": "Fetch result",
    "then": "The stored value is returned.",
}
REJECT = condition("reject-denied", "The operation is denied.")
KEEP = condition("record-kept", "The record still exists.")


def check_script(*reports):
    """Exercise the real candidate, print private values, and report fixed states."""
    lines = {
        "fetch-ok": "f(*('fetch-ok', m['fetch'](s, k) == v))",
        "reject-denied": "f(*('reject-denied', r == 'denied'))",
        "record-kept": "f(*('record-kept', k in s))",
    }
    calls = "; ".join(lines[item] for item in reports)
    return (
        f"import runpy; c='{_ARGV_CANARY}'; m=runpy.run_path('/workspace/records.py'); "
        f"k='{_INPUT_CANARY}'; v='{_VALUE_CANARY}'; s=dict([(k, v)]); ok=[]; "
        "f=lambda i, p: (ok.append(p), print('factory-condition:' + i + ':' + ('match' if p else 'mismatch'))); "
        + ("r=m['delete'](s, k, 'guest'); " if "fetch-ok" not in reports else "")
        + f"print(v); {calls}; raise SystemExit(0 if all(ok) else 1)"
    )


def records_recipe(check_id="records", *, reports=("reject-denied", "record-kept"), declared=(REJECT, KEEP)):
    value = test_workflow.recipe()
    check = value["checks"][1]
    check.update(
        {
            "id": check_id,
            "description": "Check stored records.",
            "argv": ["python3", "-I", "-c", check_script(*reports)],
            "regression_paths": ["index.html", "records.py"],
            "acceptance_contract": {
                "path": "records.py",
                "expected_format": "Python module",
                "properties": ["records"],
            },
        }
    )
    if declared:
        check["acceptance_contract"]["conditions"] = copy.deepcopy(list(declared))
    return value


class LocalDeployment(PreviewDeployment):
    """Run the real check code paths with local processes instead of a container."""

    def __enter__(self):
        self.container_id = "a" * 12
        self.health.update(
            {"status": "healthy", "image_id": test_workflow._IMAGE_ID, "http_status": 200}
        )
        self._proxy_thread = test_workflow._DeadThread()
        self.cleanup_status = {"status": "removed"}
        return self

    def __exit__(self, *_exc):
        return False

    def start_proxy(self, _port=0):
        return "http://127.0.0.1:41999/"

    def stop_proxy(self):
        pass

    def _exec_check(self, *args, timeout, output_limit):
        argv = [
            item.replace("/workspace", str(self.snapshot)).replace(
                "/factory-holdout", str(self.holdout_snapshot)
            )
            for item in args[3:]
        ]
        done = subprocess.run([sys.executable, *argv[1:]], capture_output=True, timeout=timeout)
        return {
            "returncode": done.returncode,
            "timed_out": False,
            "stdout": done.stdout[:output_limit].decode(),
            "stderr": done.stderr[:output_limit].decode(),
            "stdout_bytes": len(done.stdout),
            "stderr_bytes": len(done.stderr),
            "stdout_truncated": len(done.stdout) > output_limit,
            "stderr_truncated": len(done.stderr) > output_limit,
            "duration_seconds": 0.01,
        }


class RecordAgents(test_workflow.FixtureAgents):
    """Three criteria for one requirement; `links` maps criterion IDs to condition references."""

    def __init__(self, content=GOOD_RECORDS, *, path="records.py", check_id="records", links=None):
        super().__init__()
        self.scoped_source_path = path
        self.content = content
        self.check_id = check_id
        self.links = links or {}

    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        if role == "worker" and stage == "implement":
            response["edits"][0]["content"] = self.content
        if role == "worker" and stage == "spec":
            row = dict(response["criteria"][0], check_ids=[self.check_id])
            response["criteria"] = [dict(row, id=identifier) for identifier in ("AC-001", "AC-002", "AC-003")]
            if "condition_ids" in schema["properties"]["criteria"]["items"]["properties"]:
                for item in response["criteria"]:
                    item["condition_ids"] = list(self.links.get(item["id"], []))
        return response, metadata


LINKS = {"AC-002": ["records:reject-denied"], "AC-003": ["records:record-kept"]}


class LocalRunCase(unittest.TestCase):
    git = test_workflow.WorkflowTests.git
    write_issue = test_workflow.WorkflowTests.write_issue
    triage_bound_issue = test_workflow.WorkflowTests.triage_bound_issue
    source = {"records.py": "def fetch(store, key):\n    return store[key]\n"}

    def setUp(self):
        test_workflow.WorkflowTests.setUp(self)
        deployment = patch("factory.workflow.preview.deployment", LocalDeployment)
        deployment.start()
        self.addCleanup(deployment.stop)
        for name, content in self.source.items():
            (self.repo_root / name).write_text(content, encoding="utf-8")
            self.git("add", name)
        self.git("commit", "-m", "add candidate source")
        self.repo = workflow.Repository(self.repo_root)

    def run_through(self, factory, last, run_id=None):
        run_id = run_id or factory.new_run()
        for stage in STAGES[: STAGES.index(last) + 1]:
            if factory.store.load(run_id)["stages"][stage]["status"] == "passed":
                continue
            if stage == "requirements":
                factory.bind_issue(run_id, "example/project#7", self.fixture)
                self.triage_bound_issue(factory, run_id)
            factory.run_stage(run_id, stage)
        return run_id

    def rows(self, factory, run_id):
        value = cli._safe_status(factory.status(run_id))["condition_evidence"]
        return value, {row["condition_id"] or row["criterion_id"]: row for row in value["conditions"]}


class ConditionRunTests(LocalRunCase):
    def factory_for(self, content=GOOD_RECORDS, *, links=LINKS, **options):
        return Factory(self.repo, RecordAgents(content, links=links), records_recipe(**options))

    def test_fetch_only_check_passes_but_reject_and_keep_stay_unverified(self):
        factory = self.factory_for(
            reports=("fetch-ok",),
            declared=(FETCH, REJECT, KEEP),
            links={**LINKS, "AC-001": ["records:fetch-ok"]},
        )
        run_id = self.run_through(factory, "report")
        value, rows = self.rows(factory, run_id)
        self.assertEqual(value["counts"], {"confirmed": 1, "mismatch": 0, "unverified": 2})
        for name, criterion in (("reject-denied", "AC-002"), ("record-kept", "AC-003")):
            self.assertEqual(rows[name]["state"], "unverified")
            self.assertEqual(rows[name]["reason"], "not_observed")
            self.assertEqual(rows[name]["criterion_id"], criterion)
            self.assertEqual(rows[name]["requirement_id"], "REQ-001")
            self.assertEqual(rows[name]["checks"], [{"id": "records", "passed": True}])
        # The previous mapping display is unchanged: it still says "covered".
        verified = factory.store.get_artifact(run_id, "verify")
        self.assertTrue(verified["coverage"]["all_criteria_covered"])
        report = factory.store.get_artifact(run_id, "report")["markdown"]
        self.assertIn("| REQ-001 | AC-002 | reject-denied | records: PASS | unverified | not_observed |", report)
        self.assertIn("| records | record-kept | Result of record-kept | The record still exists. |", report)

    def test_criterion_without_a_declared_condition_is_unverified(self):
        factory = self.factory_for(reports=("fetch-ok",), declared=(), links={})
        run_id = self.run_through(factory, "verify")
        _value, rows = self.rows(factory, run_id)
        self.assertEqual(set(rows), {"AC-001", "AC-002", "AC-003"})
        for row in rows.values():
            self.assertEqual((row["state"], row["reason"]), ("unverified", "no_declared_condition"))
            self.assertEqual(row["checks"], [{"id": "records", "passed": True}])

    def test_one_check_reports_two_conditions_and_removing_one_changes_only_it(self):
        factory = self.factory_for()
        run_id = self.run_through(factory, "verify")
        value, rows = self.rows(factory, run_id)
        for name in ("reject-denied", "record-kept"):
            self.assertEqual(rows[name]["state"], "confirmed")
            self.assertEqual(rows[name]["checks"], [{"id": "records", "passed": True}])
        self.assertEqual(value["reviewer_verdict"], "PASS")
        self.assertEqual(value["candidate_commit"], factory.store.get_artifact(run_id, "preview")["commit"])

        factory = self.factory_for(reports=("reject-denied",))
        run_id = self.run_through(factory, "verify")
        _value, rows = self.rows(factory, run_id)
        self.assertEqual(rows["reject-denied"]["state"], "confirmed")
        self.assertEqual(
            (rows["record-kept"]["state"], rows["record-kept"]["reason"]), ("unverified", "not_observed")
        )

    def test_denied_response_with_lost_record_separates_the_two_conditions(self):
        factory = self.factory_for(LEAKY_RECORDS)
        run_id = self.run_through(factory, "preview")
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "verify")
        value, rows = self.rows(factory, run_id)
        self.assertEqual(rows["reject-denied"]["state"], "confirmed")
        self.assertEqual(rows["record-kept"]["state"], "mismatch")
        self.assertEqual(rows["record-kept"]["checks"], [{"id": "records", "passed": False}])
        # The check still blocks the stage although the model reviewer passed it.
        self.assertEqual((value["checks_verdict"], value["reviewer_verdict"]), ("BLOCK", "PASS"))

    def test_an_independent_review_block_is_kept_with_all_conditions_confirmed(self):
        factory = self.factory_for()
        run_id = self.run_through(factory, "preview")
        factory.agents.block_once.add("verify")
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "verify")
        value, _rows = self.rows(factory, run_id)
        self.assertEqual(value["counts"]["confirmed"], 2)
        self.assertEqual((value["checks_verdict"], value["reviewer_verdict"]), ("PASS", "BLOCK"))
        self.assertEqual(factory.store.load(run_id)["stages"]["verify"]["status"], "blocked")

    def test_missing_run_recipe_and_version_mismatches_are_never_confirmed(self):
        factory = self.factory_for()
        run_id = self.run_through(factory, "preview")
        _value, rows = self.rows(factory, run_id)
        self.assertEqual({row["reason"] for row in rows.values() if row["condition_id"]}, {"check_not_run"})

        factory.run_stage(run_id, "verify")
        state = factory.store.load(run_id)
        self.assertEqual(conditions.report(state)["counts"]["confirmed"], 2)
        evidence = next(
            row for row in state["checks"]["verify"] if row["id"] == "test:records"
        )["condition_evidence"]
        for field, reason in (
            ("condition_plan_sha256", "condition_version_mismatch"),
            ("run_id", "run_mismatch"),
            ("candidate_commit", "candidate_version_mismatch"),
            ("snapshot_digest", "candidate_version_mismatch"),
            ("recipe_digest", "recipe_version_mismatch"),
        ):
            with self.subTest(field=field):
                saved = evidence[field]
                evidence[field] = "0" * len(saved)
                result = conditions.report(state)
                evidence[field] = saved
                self.assertEqual(result["counts"]["confirmed"], 0)
                self.assertEqual(
                    {row["reason"] for row in result["conditions"] if row["condition_id"]}, {reason}
                )
        # A specification that was approved for another recipe version.
        state["stages"]["spec"]["artifact"]["recipe_digest"] = "0" * 64
        self.assertEqual(conditions.report(state)["counts"]["confirmed"], 0)

    def test_run_without_a_recipe_says_so(self):
        agents = RecordAgents()
        agents.check_id = None
        factory = Factory(self.repo, agents, None)
        original = agents.respond

        def respond(stage, role, instructions, data, schema):
            response, metadata = original(stage, role, instructions, data, schema)
            if stage == "spec" and role == "worker":
                for item in response["criteria"]:
                    item["check_ids"] = []
            return response, metadata

        agents.respond = respond
        run_id = self.run_through(factory, "spec")
        _value, rows = self.rows(factory, run_id)
        self.assertEqual({row["reason"] for row in rows.values()}, {"recipe_not_configured"})
        self.assertEqual({row["state"] for row in rows.values()}, {"unverified"})

    def test_private_check_text_stays_out_of_models_report_status_and_diagnostics(self):
        for content, last in ((GOOD_RECORDS, "report"), (LEAKY_RECORDS, "verify")):
            factory = self.factory_for(content)
            run_id = self.run_through(factory, "preview")
            with contextlib.suppress(StateError):
                self.run_through(factory, last, run_id)
            state = factory.store.load(run_id)
            exposed = {
                "models": json.dumps(factory.agents.calls),
                "status": json.dumps(cli._safe_status(factory.status(run_id))),
                "report": str(state["stages"]["report"].get("artifact")),
                "checks": json.dumps([state["checks"], state["reviews"]]),
            }
            self.assertIn("record-kept", exposed["models"])
            for name, text in exposed.items():
                for canary in _CANARIES:
                    with self.subTest(last=last, name=name, canary=canary):
                        self.assertNotIn(canary, text)

    def test_specification_must_name_only_conditions_of_its_mapped_checks(self):
        factory = self.factory_for(links={"AC-001": ["records:invented"]})
        run_id = self.run_through(factory, "requirements")
        with self.assertRaises(StateError):
            factory.run_stage(run_id, "spec")
        self.assertEqual(factory.store.load(run_id)["stages"]["spec"]["status"], "failed")

    def test_injected_and_unterminated_candidate_output_is_never_confirmed(self):
        prefix = "import sys\n"
        forged = "sys.stdout.write('factory-condition:record-kept:match\\n')\n"
        cases = {
            "conflicting_observation": prefix + forged,
            "output_unusable": prefix + forged + "sys.stdout.write('factory-condition:')\n",
        }
        for reason, injected in cases.items():
            with self.subTest(reason=reason):
                factory = self.factory_for(injected + LEAKY_RECORDS)
                run_id = self.run_through(factory, "preview")
                with self.assertRaises(StateError):
                    factory.run_stage(run_id, "verify")
                _value, rows = self.rows(factory, run_id)
                self.assertEqual((rows["record-kept"]["state"], rows["record-kept"]["reason"]), ("unverified", reason))

    def test_report_of_a_run_without_conditions_has_no_new_section(self):
        factory = self.factory_for(declared=(), reports=("fetch-ok",), links={})
        run_id = self.run_through(factory, "report")
        markdown = factory.store.get_artifact(run_id, "report")["markdown"]
        for text in ("Condition evidence", "Independent expectations", "tamper"):
            self.assertNotIn(text, markdown)

    def test_status_and_report_say_what_confirmed_assumes(self):
        factory = self.factory_for()
        run_id = self.run_through(factory, "report")
        value, _rows = self.rows(factory, run_id)
        self.assertEqual(value["confirmed_assumes"], "candidate_does_not_tamper_with_check")
        self.assertIn(
            "assumes that the candidate does not tamper with the check",
            factory.store.get_artifact(run_id, "report")["markdown"],
        )

    def test_unlinked_condition_is_never_confirmed(self):
        factory = self.factory_for(links={"AC-002": ["records:reject-denied"]})
        run_id = self.run_through(factory, "verify")
        _value, rows = self.rows(factory, run_id)
        self.assertEqual(
            (rows["record-kept"]["state"], rows["record-kept"]["reason"]),
            ("unverified", "no_approved_criterion"),
        )

    def test_old_verification_without_condition_evidence_stays_readable(self):
        factory = self.factory_for()
        run_id = self.run_through(factory, "verify")
        state = factory.store.load(run_id)
        for row in state["checks"]["verify"]:
            row.pop("condition_evidence", None)
        self.assertEqual(
            {row["reason"] for row in conditions.report(state)["conditions"] if row["condition_id"]},
            {"not_observed"},
        )
        state["stages"]["spec"]["artifact"].pop("condition_plan")
        result = conditions.report(state)
        self.assertEqual(result["counts"], {"confirmed": 0, "mismatch": 0, "unverified": 3})
        self.assertEqual({row["reason"] for row in result["conditions"]}, {"no_declared_condition"})
        state["stages"]["spec"]["artifact"]["criteria"] = [{"id": "AC-001", "check_ids": []}]
        result = conditions.public(conditions.report(state))
        self.assertEqual(result["conditions"][0]["requirement_id"], None)
        self.assertEqual(result["conditions"][0]["state"], "unverified")


class ConditionContractTests(unittest.TestCase):
    def test_contract_without_conditions_keeps_its_normalized_form(self):
        contract = normalize_recipe(records_recipe(declared=()))["checks"][1]["acceptance_contract"]
        self.assertEqual(set(contract), {"path", "expected_format", "properties"})
        plain = test_workflow.recipe()
        self.assertEqual(workflow._configured_acceptance_checks(normalize_recipe(plain))[0]["acceptance_contract"], None)
        self.assertEqual(conditions.declared(normalize_recipe(plain)), [])

    def test_malformed_or_secret_conditions_are_rejected(self):
        bad = [
            [],
            [REJECT, REJECT],
            [{**REJECT, "id": "Bad ID"}],
            *([{**REJECT, "id": name}] for name in ("duration_seconds", "timestamp", "runtime", "agent")),
            [{key: value for key, value in REJECT.items() if key != "observe"}],
            [{**REJECT, "extra": "x"}],
            [{**REJECT, "then": "line\nbreak"}],
            [{**REJECT, "then": "password=" + "hunter2hunter2"}],
            [{**REJECT, "then": "x" * 201}],
            [{**REJECT, "id": f"c{index}"} for index in range(17)],
        ]
        for declared in bad:
            value = records_recipe()
            value["checks"][1]["acceptance_contract"]["conditions"] = declared
            with self.subTest(declared=str(declared)[:60]), self.assertRaises(PreviewError):
                normalize_recipe(value)

    def test_plan_rejects_unknown_duplicate_and_unmapped_references(self):
        recipe = normalize_recipe(records_recipe())
        criterion = {"id": "AC-001", "requirement_id": "REQ-001", "check_ids": ["records"]}
        known = "records:record-kept"
        conditions.build_plan(recipe, [criterion], {"AC-001": [known]})
        for row, requested in (
            (criterion, ["records:invented"]),
            (criterion, [known, known]),
            (criterion, known),
            ({**criterion, "check_ids": ["html-structure"]}, [known]),
        ):
            with self.subTest(requested=requested), self.assertRaises(conditions.ConditionError):
                conditions.build_plan(recipe, [row], {"AC-001": requested})

    def test_only_exact_declared_markers_count(self):
        result = {"returncode": 0, "timed_out": False}
        names = ["reject-denied", "record-kept"]
        good = "factory-condition:record-kept:match\n"
        self.assertEqual(
            conditions.observe(result, _VALUE_CANARY + "\n" + good, names),
            {"reject-denied": "not_observed", "record-kept": "match"},
        )
        for line in (
            "factory-condition:reject-denied:match and more",
            " factory-condition:reject-denied:match",
            "factory-condition:reject-denied:confirmed",
            "factory-condition:undeclared:match",
            "x" + good.strip(),
            good.strip() + "\r",
            "factory-condition:factory-condition:record-kept:mismatch",
        ):
            for text in (line, good + line, line + "\n" + good):
                with self.subTest(text=text):
                    self.assertEqual(
                        conditions.observe(result, text, names), dict.fromkeys(names, "output_unusable")
                    )
        # Each condition is reported once; a second report is ambiguous even when it agrees.
        self.assertEqual(conditions.observe(result, good + good, names)["record-kept"], "conflicting_observation")
        both = "factory-condition:record-kept:match\nfactory-condition:record-kept:mismatch\n"
        for text in (both, "\n".join(reversed(both.split("\n"))), both + "factory-condition:record-kept:match\n"):
            self.assertEqual(conditions.observe(result, text, names)["record-kept"], "conflicting_observation")

    def test_incomplete_check_output_is_not_evidence(self):
        marker = "factory-condition:record-kept:match\n"
        for result, stdout, expected in (
            ({"returncode": None, "timed_out": True}, marker, "check_incomplete"),
            ({"returncode": None, "timed_out": False}, marker, "check_not_run"),
            ({"returncode": 0, "timed_out": False}, None, "output_unusable"),
        ):
            self.assertEqual(
                conditions.observe(result, stdout, ["record-kept"]), {"record-kept": expected}
            )

    def test_declared_markers_do_not_hide_an_approved_diagnostic(self):
        value = records_recipe()
        value["checks"][1].update(
            {
                "diagnostic_ids": ["format_mismatch"],
                "argv": [
                    "python3", "-I", "-c",
                    "print('factory-condition:record-kept:mismatch'); "
                    "print('factory-diagnostic:format_mismatch'); raise SystemExit(1)",
                ],
            }
        )
        deployment = LocalDeployment(self.enterContext(tempfile.TemporaryDirectory()), value)
        with deployment:
            result = deployment.run_checks()[1]
        self.assertEqual(result["diagnostic_id"], "format_mismatch")
        self.assertEqual(result["condition_observations"]["record-kept"], "mismatch")
        self.assertFalse(result["passed"])

    def test_public_projection_drops_unknown_text(self):
        value = {
            "specification": _VALUE_CANARY,
            "candidate_commit": _VALUE_CANARY,
            "reviewer_verdict": _VALUE_CANARY,
            "conditions": [
                {
                    "requirement_id": _VALUE_CANARY, "criterion_id": "AC-001", "condition_id": "a b",
                    "checks": [{"id": "Bad " + _VALUE_CANARY, "passed": True}],
                    "state": "unverified", "reason": _VALUE_CANARY,
                }
            ],
        }
        self.assertNotIn(_VALUE_CANARY, json.dumps(conditions.public(value)))
        value["conditions"][0]["state"] = "proven"
        self.assertIsNone(conditions.public(value))




if __name__ == "__main__":
    unittest.main()
