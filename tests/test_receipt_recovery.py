"""Receipts of a recovered run, checked through the real command line.

The agents and the preview are synthetic: no model and no container is used. The
fake preview reads the exported snapshot, so a result depends on the candidate.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import cli, delivery, risk
from factory.state import STAGES, Store
from factory.workflow import Factory
from test_workflow import FakeDeployment, FixtureAgents
from test_workflow import recipe as workflow_recipe


CHECK_ID = "review-heading"
BASE_PAGE = "<h1>Checkout</h1>\n<p>Contact us</p>\n"
REGRESSED_PAGE = "<h1>Checkout review</h1>\n"
CORRECTED_PAGE = "<h1>Checkout review</h1>\n<p>Contact us</p>\n"
CRASHED = 23


class _Agents(FixtureAgents):
    page = CORRECTED_PAGE

    def respond(self, stage, role, instructions, data, schema):
        response, metadata = super().respond(stage, role, instructions, data, schema)
        # A forked process has its own copy of the counter.
        metadata["session_id"] = f"{metadata['session_id']}-{os.getpid()}"
        self.calls[-1]["session_id"] = metadata["session_id"]
        if (stage, role) == ("implement", "worker"):
            response["edits"] = [{"path": "index.html", "content": self.page}]
        return response, metadata


class _Deployment(FakeDeployment):
    """The acceptance check passes only while the page keeps its contact line."""

    def __init__(self, snapshot, recipe_value, *, holdout_snapshot=None, **options):
        super().__init__(snapshot, recipe_value, **options)

    def run_holdout_checks(self, checks):
        return self._run_checks(checks)

    def _run_checks(self, checks):
        kept = "Contact us" in (self.snapshot / "index.html").read_text(encoding="utf-8")
        results = super()._run_checks(checks)
        for result in results:
            if result["id"] == CHECK_ID and not kept:
                result.update(
                    passed=False, exit_code=1,
                    diagnostic_status="reported", diagnostic_id="missing_expected_field",
                )
        return results


@unittest.skipUnless(os.name == "posix", "preview and verify need macOS or Linux")
class ReceiptRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        # Environment variables also reach the commands run as a new process.
        environment = {
            "HOME": str(self.root / "home"),
            "XDG_STATE_HOME": str(self.root / "state"),
            "DARK_FACTORY_AUTH_DIR": str(self.root / "auth"),
        }
        for active in (
            patch.dict(os.environ, environment),
            patch("factory.workflow.preview.deployment", _Deployment),
            patch(
                "factory.workflow.preview.run_residue",
                return_value={"status": "absent", "active": 0, "expired": 0},
            ),
            # The person at the terminal agrees; the dialog has its own tests.
            patch.object(cli, "confirm_on_terminal"),
        ):
            active.start()
            self.addCleanup(active.stop)
        self.repo_root = self.root / "repo"
        self.repo_root.mkdir()
        self.git("init", "--initial-branch=main")
        self.git("config", "user.email", "receipt@example.invalid")
        self.git("config", "user.name", "Receipt Fixture")
        self.git("remote", "add", "origin", "https://github.com/example/project.git")
        (self.repo_root / "index.html").write_text(BASE_PAGE, encoding="utf-8")
        self.git("add", "index.html")
        self.git("commit", "-m", "base")
        self.issue = self.write_json("issue.json", {
            "number": 7,
            "title": "Update the checkout heading",
            "body": "Please change the heading shown on the checkout page.",
            "state": "OPEN",
            "url": "https://github.com/example/project/issues/7",
            "repository": "example/project",
        })
        recipe = workflow_recipe()
        next(item for item in recipe["checks"] if item["id"] == CHECK_ID).update(
            baseline_mode="compare", diagnostic_ids=["missing_expected_field"]
        )
        self.recipe = self.write_json("recipe.json", recipe)
        self.agents = _Agents()
        self.scenario = []

    def write_json(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value), encoding="utf-8")
        return str(path)

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo_root), *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    def cli(self, *args):
        """Run one command with a new Factory, as every real invocation does."""
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(
                [*args, "--repo", str(self.repo_root)],
                factory_factory=lambda repo, _agents, recipe=None, **options: Factory(
                    repo, self.agents, recipe, **options
                ),
            )
        return code, stdout.getvalue(), stderr.getvalue()

    def ok(self, *args):
        code, stdout, stderr = self.cli(*args)
        self.assertEqual(code, 0, stderr)
        return json.loads(stdout)

    def refused(self, run_id, reason_code, *args):
        """The command fails, prints no receipt, and gives the advice for this reason."""
        code, stdout, stderr = self.cli(*args)
        self.assertEqual((code, stdout), (1, ""))
        error = json.loads(stderr)
        self.assertEqual((error["error"], error["error_type"]), ("operation_failed", "DeliveryError"))
        self.assertEqual(error["run_id"], run_id)
        self.assertEqual(error.get("reason_code"), reason_code)
        if reason_code is None:
            self.assertNotIn("next_action", error)
        else:
            self.assertEqual(error["next_action"], delivery.NEXT_ACTIONS[reason_code])
        return error["message"]

    def new_process(self, *args):
        """Run a delivery command in a real new interpreter that shares only the disk."""
        environment = os.environ | {"PYTHONPATH": str(Path(cli.__file__).resolve().parents[1])}
        result = subprocess.run(
            [sys.executable, "-m", "factory", *args, "--repo", str(self.repo_root)],
            env=environment, capture_output=True, text=True, check=False, timeout=60,
        )
        return result.returncode, result.stdout, result.stderr

    def start(self, page, *options, through="verify"):
        self.agents.page = page
        return self.cli(
            "start", "--issue", "example/project#7", "--issue-fixture", self.issue,
            "--recipe", self.recipe, "--through", through, "--allow-model-data", *self.scenario, *options,
        )

    def verify_command(self, run_id):
        return ("stage", "verify", "--run", run_id, "--recipe", self.recipe,
                "--allow-model-data", *self.scenario)

    def receipt_command(self, run_id):
        return ("delivery", "receipt", "--run", run_id, *self.scenario)

    def check_command(self, run_id, receipt):
        path = receipt if isinstance(receipt, str) else self.write_json("receipt.json", receipt)
        return ("delivery", "verify", "--run", run_id, "--receipt", path, *self.scenario)

    def store(self):
        # The tests read what is on disk, never an object the commands used.
        return Store(self.repo_root / "codekb" / "state" / ".git")

    def state(self, run_id):
        return self.store().load(run_id)

    def everything(self):
        """Every saved run byte for byte, every Git ref, and the number of model calls."""
        runs = {
            path.parent.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (self.repo_root / "codekb").rglob("state.sqlite3")
        }
        self.assertTrue(runs)
        return runs, self.git("for-each-ref"), len(self.agents.calls)

    def failed_run(self):
        code, _stdout, stderr = self.start(REGRESSED_PAGE)
        self.assertEqual(code, 1)
        error = json.loads(stderr)
        self.assertEqual(error["stage"], "verify")
        return error["run_id"]

    def recovered_run(self, source, through="verify"):
        code, stdout, stderr = self.start(CORRECTED_PAGE, "--recover-from", source, through=through)
        self.assertEqual(code, 0, stderr)
        return json.loads(stdout)["run_id"]

    def crash_in_verify(self, run_id, *, saved):
        """End a real process just before or just after it commits the verify result."""
        pid = os.fork()
        if pid == 0:
            try:
                real_write = Store._write_state
                real_finalize = Store._finalize_reviewed_attempt

                def write(db, state):
                    real_write(db, state)
                    if state["stages"]["verify"]["status"] == "passed":
                        os._exit(CRASHED)  # written, but the transaction is still open

                def finalize(store, *arguments):
                    real_finalize(store, *arguments)
                    os._exit(CRASHED)

                target = (
                    patch.object(Store, "_finalize_reviewed_attempt", finalize)
                    if saved
                    else patch.object(Store, "_write_state", staticmethod(write))
                )
                with target:
                    self.cli(*self.verify_command(run_id))
            finally:
                os._exit(99)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), CRASHED)

    def test_failed_run_recovers_into_a_new_run_with_its_own_receipt(self):
        run_a = self.failed_run()
        status = self.ok("status", "--run", run_a)["status"]
        recovery = status["verification_recovery"]
        self.assertEqual(
            (recovery["classification"], recovery["reason_code"], recovery["check_id"]),
            ("candidate_revision_required", "candidate_regression", CHECK_ID),
        )
        self.assertIn("no valid reviewed verification chain", self.refused(run_a, "run_not_ready", *self.receipt_command(run_a)))
        saved_a = self.state(run_a)
        calls_before = len(self.agents.calls)

        # Only analyze runs before the issue is bound again.
        code, stdout, stderr = self.cli("start", "--recover-from", run_a, "--through", "analyze", "--allow-model-data")
        self.assertEqual(code, 0, stderr)
        run_b = json.loads(stdout)["run_id"]
        fresh = self.state(run_b)
        self.assertNotEqual(run_b, run_a)
        self.assertIsNone(fresh["issue"])
        self.assertEqual(
            {stage: fresh["stages"][stage]["status"] for stage in STAGES},
            {stage: "passed" if stage == "analyze" else "pending" for stage in STAGES},
        )
        for name in ("reviews", "checks"):
            self.assertLessEqual(set(fresh[name]), {"analyze"})
        for name in ("approval_requirements", "operator_approvals", "risk_approvals"):
            self.assertFalse(fresh.get(name))
        latest = saved_a["stages"]["verify"]["history"][-1]
        self.assertEqual(fresh["recovery"]["from_run"], run_a)
        self.assertEqual(fresh["recovery"]["verify_artifact_sha256"], latest["artifact_sha256"])
        self.assertEqual(fresh["recovery"]["verify_review_sha256"], latest["review_sha256"])

        self.agents.page = CORRECTED_PAGE
        self.ok(
            "issue", "--issue", "example/project#7", "--issue-fixture", self.issue, "--run", run_b,
            "--recipe", self.recipe, "--through", "preview", "--allow-model-data",
        )
        # Verification has not run: the receipt is refused, not taken from A.
        self.assertIn("no valid reviewed verification chain", self.refused(run_b, "run_not_ready", *self.receipt_command(run_b)))
        gate = self.ok("status", "--run", run_b)["status"]["stop_gate"]
        self.assertEqual((gate["stage"], gate["reason"]), ("verify", "stage_pending"))
        self.ok(*self.verify_command(run_b))

        # B asked its own worker and reviewer for every stage.
        used = {(call["stage"], call["role"]) for call in self.agents.calls[calls_before:]}
        for stage in ("requirements", "spec", "implement"):
            self.assertIn((stage, "worker"), used)
        state_b = self.state(run_b)
        sessions = {item["session_id"] for item in state_b["reviews"].values()}
        self.assertEqual(len(sessions), len(STAGES) - 1)
        self.assertFalse(sessions & {item["session_id"] for item in saved_a["reviews"].values()})

        # An approval that B needs is not taken from A either.
        self.ok("approval", "require", "--run", run_b, "--stage", "verify")
        self.refused(run_b, "run_not_ready", *self.receipt_command(run_b))
        shown = self.ok("status", "--run", run_b)["status"]["stages"]["verify"]
        self.assertEqual((shown["status"], shown["operator_approval"]), ("passed", {"status": "pending"}))
        self.ok("approval", "approve", "--run", run_b, "--stage", "verify")
        receipt = self.ok(*self.receipt_command(run_b))
        state_b = self.state(run_b)
        self.assertEqual(receipt["identity"]["run_id"], run_b)
        self.assertEqual(receipt["identity"]["candidate_sha"], self.git("rev-parse", f"factory/{run_b}"))
        self.assertNotEqual(receipt["identity"]["candidate_sha"], fresh["recovery"]["candidate_commit"])
        self.assertEqual(
            receipt["identity"]["recipe_sha256"], state_b["stages"]["spec"]["artifact"]["recipe_digest"]
        )
        self.assertEqual(
            receipt["provenance"],
            {
                f"{stage}_{field}": state_b["stages"][stage][field]
                for stage in ("graph", "spec", "implement", "preview", "verify")
                for field in ("artifact_sha256", "review_sha256")
            },
        )
        self.assertEqual(state_b["recovery"], fresh["recovery"])
        self.assertEqual(self.state(run_a), saved_a)

        # Checking again changes neither the answer nor anything saved.
        before = self.everything()
        answers = [self.ok(*self.check_command(run_b, receipt)) for _ in range(2)]
        self.assertEqual(answers[0], answers[1])
        self.assertEqual(answers[0]["receipt_sha256"], receipt["receipt_sha256"])
        self.assertEqual(self.ok(*self.receipt_command(run_b)), receipt)
        self.assertEqual(self.everything(), before)

    def test_process_that_ends_before_the_result_is_saved_leaves_nothing_to_issue(self):
        run_b = self.recovered_run(self.failed_run(), through="preview")
        self.crash_in_verify(run_b, saved=False)
        self.assertEqual(self.state(run_b)["stages"]["verify"]["status"], "running")
        self.assertIn("no valid reviewed verification chain", self.refused(run_b, "run_not_ready", *self.receipt_command(run_b)))
        code, stdout, _stderr = self.new_process(*self.receipt_command(run_b))
        self.assertEqual((code, stdout), (1, ""))

        self.ok(*self.verify_command(run_b))
        verify = self.state(run_b)["stages"]["verify"]
        self.assertEqual([item["status"] for item in verify["history"]], ["interrupted", "passed"])
        receipt = self.ok(*self.receipt_command(run_b))
        self.assertEqual(receipt["provenance"]["verify_artifact_sha256"], verify["artifact_sha256"])
        self.assertTrue(self.ok(*self.check_command(run_b, receipt))["valid"])

    def test_process_that_ends_after_the_result_is_saved_can_issue_after_a_restart(self):
        run_b = self.recovered_run(self.failed_run(), through="preview")
        self.crash_in_verify(run_b, saved=True)
        before = self.everything()
        code, stdout, stderr = self.new_process(*self.receipt_command(run_b))
        self.assertEqual(code, 0, stderr)
        receipt = json.loads(stdout)
        code, stdout, stderr = self.new_process(*self.check_command(run_b, receipt))
        self.assertEqual(code, 0, stderr)
        self.assertTrue(json.loads(stdout)["valid"])
        # Running verify again reuses the saved result instead of adding one.
        self.ok(*self.verify_command(run_b))
        self.assertEqual(self.state(run_b)["stages"]["verify"]["attempts"], 1)
        self.assertEqual(self.ok(*self.receipt_command(run_b)), receipt)
        self.assertEqual(self.everything(), before)

    def test_receipt_is_refused_for_the_failed_run_and_for_another_passed_run(self):
        run_a = self.failed_run()
        run_b = self.recovered_run(run_a)
        code, stdout, stderr = self.start(CORRECTED_PAGE)
        self.assertEqual(code, 0, stderr)
        run_c = json.loads(stdout)["run_id"]
        receipts = {run: self.ok(*self.receipt_command(run)) for run in (run_b, run_c)}
        self.assertEqual(
            receipts[run_b]["identity"]["base_revision"], receipts[run_c]["identity"]["base_revision"]
        )
        for run, receipt in receipts.items():
            self.assertTrue(self.ok(*self.check_command(run, receipt))["valid"])
        before = self.everything()
        for other in (run_a, run_c):
            with self.subTest(other="failed" if other == run_a else "passed"):
                # Not the refusal of an unfinished run.
                self.assertEqual(
                    self.refused(other, "receipt_of_another_run", *self.check_command(other, receipts[run_b])),
                    "Receipt run ID does not match the requested run.",
                )
        self.assertEqual(self.everything(), before)

    def test_receipt_that_mixes_results_of_another_run_is_refused(self):
        run_a = self.failed_run()
        run_b = self.recovered_run(run_a)
        code, stdout, stderr = self.start(CORRECTED_PAGE)
        self.assertEqual(code, 0, stderr)
        run_c = json.loads(stdout)["run_id"]
        receipt = self.ok(*self.receipt_command(run_b))
        latest = self.state(run_a)["stages"]["verify"]["history"][-1]
        sources = {
            "failed": {f"verify_{field}": latest[field] for field in ("artifact_sha256", "review_sha256")},
            "passed": self.ok(*self.receipt_command(run_c))["provenance"],
        }
        before = self.everything()
        for name, provenance in sources.items():
            with self.subTest(source=name):
                mixed = json.loads(json.dumps(receipt))
                mixed["provenance"].update(
                    {key: value for key, value in provenance.items() if key.startswith("verify_")}
                )
                mixed.pop("receipt_sha256")
                mixed["receipt_sha256"] = delivery.canonical_sha256(mixed)
                # The file alone is well formed; only the saved run shows the mix.
                delivery.verify_receipt(mixed)
                self.assertEqual(
                    self.refused(run_b, "receipt_not_current", *self.check_command(run_b, mixed)),
                    "Receipt does not match the current local approved run.",
                )
        self.assertTrue(self.ok(*self.check_command(run_b, receipt))["valid"])
        self.assertEqual(self.everything(), before)

    def test_moved_candidate_and_changed_scenario_are_refused_until_restored(self):
        scenario = {
            "schema_version": 1,
            "files": [{"path": "tests/checkout.py", "content": "assert True\n"}],
            "checks": [{
                "id": "checkout-holdout", "category": "acceptance",
                "description": "Check the external checkout scenario.", "file": "tests/checkout.py",
                "argv": ["python3", "-I", "/factory-holdout/tests/checkout.py"],
            }],
        }
        path = self.write_json("scenario.json", scenario)
        self.scenario = ["--holdout-scenario", path]
        run_a = self.failed_run()
        run_b = self.recovered_run(run_a)
        receipt = self.ok(*self.receipt_command(run_b))
        self.assertIn(
            {"kind": "operator_scenario", "id": "checkout-holdout", "passed": True},
            receipt["verification"]["checks"],
        )
        receipt_path = self.write_json("receipt.json", receipt)
        check = self.check_command(run_b, receipt_path)
        before = self.everything()
        self.assertTrue(self.ok(*check)["valid"])

        ref = f"refs/heads/factory/{run_b}"
        for name in ("main", f"factory/{run_a}", None):
            with self.subTest(moved_to=name):
                if name is None:
                    self.git("update-ref", "-d", ref)
                    message = "Approved candidate ref is unavailable."
                else:
                    self.git("update-ref", ref, self.git("rev-parse", name))
                    message = "Live candidate ref differs from the reviewed preview."
                moved = self.everything()
                # Issuing again or verifying again cannot help, so neither is advised.
                self.ok(*self.verify_command(run_b))
                for command in (check, self.receipt_command(run_b)):
                    self.assertEqual(self.refused(run_b, "candidate_ref_changed", *command), message)
                self.assertEqual(self.everything(), moved)
                # The advice: status still names the branch and its reviewed commit.
                branch = self.ok("status", "--run", run_b)["status"]["branch"]
                self.git("branch", "--force", branch["name"], branch["commit"])
                self.assertTrue(self.ok(*check)["valid"])
        self.assertTrue(self.ok(*check)["valid"])

        changed = json.loads(json.dumps(scenario))
        changed["files"][0]["content"] = "assert 1\n"
        self.write_json("scenario.json", changed)
        self.assertEqual(
            self.refused(run_b, "scenario_mismatch", *check), "Operator scenario does not match the reviewed preview."
        )
        self.write_json("scenario.json", scenario)
        self.assertIn("must be supplied", self.refused(run_b, "scenario_mismatch", *check[:-2]))
        self.assertTrue(self.ok(*check)["valid"])
        self.assertEqual(self.everything(), before)

    def test_advice_is_given_only_where_it_solves_the_refusal(self):
        code, stdout, stderr = self.start(CORRECTED_PAGE)
        self.assertEqual(code, 0, stderr)
        run = json.loads(stdout)["run_id"]
        receipt = self.ok(*self.receipt_command(run))
        damaged = json.loads(json.dumps(receipt)) | {"receipt_sha256": "0" * 64}
        self.assertEqual(
            self.refused(run, "receipt_not_current", *self.check_command(run, damaged)),
            "Receipt digest does not match its contents.",
        )
        # A receipt issued before a required approval is replaced by a new one.
        self.ok("approval", "require", "--run", run, "--stage", "verify")
        self.ok("approval", "approve", "--run", run, "--stage", "verify")
        self.refused(run, "receipt_not_current", *self.check_command(run, receipt))
        self.assertTrue(self.ok(*self.check_command(run, self.ok(*self.receipt_command(run))))["valid"])

        huge = self.root / "huge.json"
        huge.write_text('{"schema_version": ' + "9" * 5_000 + "}", encoding="utf-8")
        scenario = self.write_json("bad-scenario.json", {"schema_version": 1})
        self.assertIn("must be valid UTF-8 JSON", self.refused(run, None, *self.check_command(run, str(huge))))
        self.assertIn("unsupported shape", self.refused(
            run, None, *self.receipt_command(run), "--holdout-scenario", scenario))
        unknown = "f" * 32
        self.refused(unknown, None, *self.receipt_command(unknown))
        self.assertIn("has not started", self.refused(run, None, "delivery", "provider", "stop", "--run", run))

    def test_old_receipt_file_is_replaced_by_a_receipt_of_the_current_run(self):
        runs = []
        for _ in range(2):
            code, stdout, stderr = self.start(CORRECTED_PAGE)
            self.assertEqual(code, 0, stderr)
            runs.append(json.loads(stdout)["run_id"])
        old_file = self.ok(*self.receipt_command(runs[0]))
        old_file["verification"]["change_risk"]["report"]["schema_version"] = 1
        old_file.pop("receipt_sha256")
        old_file["receipt_sha256"] = delivery.canonical_sha256(old_file)
        for run in runs:
            with self.subTest(issued_by="the same run" if run == runs[0] else "another run"):
                self.assertEqual(
                    self.refused(run, "receipt_not_current", *self.check_command(run, old_file)),
                    "Receipt was judged by older change-risk rules.",
                )
                # The advice: issue the receipt of the requested run and check that.
                self.assertTrue(self.ok(*self.check_command(run, self.ok(*self.receipt_command(run))))["valid"])

    def stricter_rules(self):
        """Later rules treat the page as a control file, so older results are outdated."""
        real = risk.control_file_signals
        return patch.object(
            risk, "control_file_signals",
            lambda path: {"agent_instruction_signal"} if path == "index.html" else real(path),
        )

    def run_waiting_for_risk_approval(self):
        code, _stdout, stderr = self.start(CORRECTED_PAGE)
        self.assertEqual(code, 1)
        run = json.loads(stderr)["run_id"]
        gate = self.ok("status", "--run", run)["status"]["stop_gate"]
        self.assertEqual((gate["stage"], gate["reason"]), ("preview", "change_risk_approval_required"))
        return run, gate["next_action"]

    def approve_and_finish(self, run, *approve):
        plan = b"Restore index.html from the base commit.\nCheck that the checkout page shows its heading.\n"
        with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(plan), encoding="utf-8")):
            self.ok(*approve)
        for stage in ("preview", "verify"):
            self.ok("stage", stage, *self.verify_command(run)[2:])

    def test_old_receipt_file_of_an_outdated_run_leads_to_a_new_run(self):
        code, stdout, stderr = self.start(CORRECTED_PAGE)
        self.assertEqual(code, 0, stderr)
        old_run = json.loads(stdout)["run_id"]
        old_file = self.ok(*self.receipt_command(old_run))
        with self.stricter_rules():
            self.assertEqual(
                self.refused(old_run, "receipt_not_current", *self.check_command(old_run, old_file)),
                "Receipt was judged by older change-risk rules.",
            )
            self.refused(old_run, "new_run_required", *self.receipt_command(old_run))
            run, _action = self.run_waiting_for_risk_approval()
            self.approve_and_finish(
                run, "approval", "approve", "--run", run, "--stage", "implement",
                "--recipe", self.recipe, "--rollback-plan", "-",
            )
            receipt = self.ok(*self.receipt_command(run))
            self.assertEqual(receipt["verification"]["change_risk"]["approval"], "approved")
            self.assertTrue(self.ok(*self.check_command(run, receipt))["valid"])

    def test_risk_approval_command_printed_by_status_works(self):
        with self.stricter_rules():
            run, action = self.run_waiting_for_risk_approval()
            command = action.partition("| factory ")[2].partition(" (")[0]
            for placeholder, value in (("<PATH>", str(self.repo_root)), ("<RECIPE_PATH>", self.recipe)):
                self.assertIn(placeholder, command)
                command = command.replace(placeholder, value)
            self.approve_and_finish(run, *shlex.split(command))
            self.assertTrue(self.ok(*self.check_command(run, self.ok(*self.receipt_command(run))))["valid"])

    def test_plan_without_an_approval_names_the_approval_only(self):
        code, stdout, stderr = self.start(CORRECTED_PAGE)
        self.assertEqual(code, 0, stderr)
        run = json.loads(stdout)["run_id"]
        self.assertIn("requires explicit current operator approval", self.refused(
            run, None, "delivery", "pr-plan", "--run", run, "--target-repository", "example/project",
            "--target-ref", "main", "--target-sha", self.git("rev-parse", "main"),
        ))

    def test_missing_snapshot_asks_for_a_new_run(self):
        code, stdout, stderr = self.start(CORRECTED_PAGE)
        self.assertEqual(code, 0, stderr)
        run = json.loads(stdout)["run_id"]
        snapshot = Path(self.state(run)["stages"]["preview"]["artifact"]["snapshot_path"])
        snapshot.rename(snapshot.with_name("moved-away"))
        self.assertIn("could not be re-read", self.refused(run, "new_run_required", *self.receipt_command(run)))

    def test_version_1_receipt_stays_readable_but_cannot_prove_the_recovered_run(self):
        run_b = self.recovered_run(self.failed_run())
        receipt = self.ok(*self.receipt_command(run_b))
        legacy = json.loads(json.dumps(receipt))
        legacy["schema_version"] = 1
        legacy["verification"].pop("change_risk")
        for stage in ("graph", "implement"):
            for field in ("artifact_sha256", "review_sha256"):
                legacy["provenance"].pop(f"{stage}_{field}")
        legacy.pop("receipt_sha256")
        legacy["receipt_sha256"] = delivery.canonical_sha256(legacy)
        path = self.write_json("legacy.json", legacy)
        self.assertEqual(delivery.load_receipt(path), legacy)
        before = self.everything()
        self.assertEqual(
            self.refused(run_b, "receipt_not_current", *self.check_command(run_b, path)),
            "Version 1 receipts are readable but cannot prove a current run.",
        )
        self.assertEqual(json.loads(Path(path).read_text(encoding="utf-8")), legacy)
        self.assertTrue(self.ok(*self.check_command(run_b, receipt))["valid"])
        self.assertEqual(self.everything(), before)


if __name__ == "__main__":
    unittest.main()
