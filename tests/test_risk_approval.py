import contextlib
import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import cli, risk, workflow
from factory.state import STAGES, StateError, Store, _digest, _stable_artifact_digest


REVISION = "a" * 40
ROLLBACK_PLAN = (
    "Revert the candidate commit to the last release; redeploy it and verify "
    "the checkout health and regression checks."
)


def _issue():
    return {
        "number": 12,
        "title": "Update checkout behavior",
        "body": "Keep the change scoped to checkout.",
        "url": "https://github.com/example/project/issues/12",
        "state": "open",
    }


def _review(stage, *, session_id=None, verdict="PASS"):
    return {
        "verdict": verdict,
        "evidence": [f"reviewed {stage}"],
        "session_id": session_id or f"reviewer-{stage}",
        "checks": [{"id": "fixture", "passed": verdict == "PASS"}],
    }


class RiskApprovalTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = Store(Path(self.temporary.name) / "state")
        self.cli_repo = Path(self.temporary.name) / "cli-repo"
        self.cli_repo.mkdir()
        subprocess.run(
            ["git", "init", "--initial-branch=main", str(self.cli_repo)],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(self.cli_repo), "config", "user.email", "risk-test@example.invalid"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(self.cli_repo), "config", "user.name", "Risk Test"],
            check=True,
        )
        (self.cli_repo / "README.md").write_text("CLI status fixture.\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(self.cli_repo), "add", "--", "README.md"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(self.cli_repo), "commit", "-m", "create CLI status fixture"],
            check=True,
            capture_output=True,
        )

    def _build_run(self, *, band="high", with_review_records=True):
        run_id = self.store.create(REVISION)
        self.store.bind_issue(run_id, _issue())
        stage_artifacts = {
            "analyze": {"summary": "bounded analysis"},
            "graph": {"revision": REVISION, "nodes": [], "edges": []},
            "requirements": {"summary": "checkout requirements", "requirements": []},
            "spec": {
                "recipe_digest": None,
                "acceptance_mapping_status": "unevaluated",
            },
        }
        for stage in STAGES[: STAGES.index("implement")]:
            artifact = stage_artifacts[stage]
            self.store.run_stage(
                run_id,
                stage,
                lambda _state, value=artifact: value,
                lambda _artifact, _state, name=stage: _review(name),
            )

        state = self.store.load(run_id)
        graph = state["stages"]["graph"]["artifact"]
        path = "README.md" if band == "low" else "src/checkout.py"
        content = "Checkout implementation\n" if band != "low" else "Document checkout behavior\n"
        edits = [{"path": path, "content": content}]
        omissions = []
        initial_reasons = []
        final_reasons = []
        reasons = ["inert_document_only"] if band == "low" else ["business_logic_change"]
        affected_paths = [path]
        if band == "unknown":
            reasons = ["analysis_coverage_incomplete"]
            omissions = [
                {
                    "reason": "analysis_coverage_incomplete",
                    "count": 1,
                    "paths": [path],
                    "paths_truncated": False,
                }
            ]
            initial_reasons = ["analysis_coverage_incomplete"]
            final_reasons = ["analysis_coverage_incomplete"]
        recipe_digest = _digest(None)
        report = {
            "schema_version": risk.REPORT_SCHEMA_VERSION,
            "band": band,
            "reasons": reasons,
            "base_revision": REVISION,
            "graph_digest": _digest(graph),
            "edit_digest": _digest(edits),
            "recipe_digest": recipe_digest,
            "changed_paths": [path],
            "affected_paths": affected_paths,
            "omissions": omissions,
            "investigation": {
                "initial_reasons": initial_reasons,
                "final_reasons": final_reasons,
                "reread_paths": [path] if band == "unknown" else [],
            },
        }
        self.assertTrue(
            risk.validate_change_risk(
                report,
                base_revision=REVISION,
                graph_digest=_digest(graph),
                edit_digest=_digest(edits),
                recipe_digest=recipe_digest,
                changed_paths=[path],
            )
        )
        implementation = {
            "base_revision": REVISION,
            "edits": edits,
            "graph_digest": _digest(graph),
            "edit_digest": _digest(edits),
            "recipe_digest": recipe_digest,
            "change_risk": report,
            "agent": {"session_id": "worker-implement"},
        }

        review = _review("implement")
        if with_review_records and band in {"high", "unknown"}:
            records = []
            for session, evidence in (
                ("risk-review-one", "1" * 64),
                ("risk-review-two", "2" * 64),
            ):
                records.append(
                    {
                        "verdict": "PASS",
                        "session_sha256": hashlib.sha256(session.encode("utf-8")).hexdigest(),
                        "evidence_sha256": evidence,
                    }
                )
                review["evidence"].append(
                    "change_risk_review_evidence_sha256:" + evidence
                )
            review["change_risk_reviews"] = records

        self.store.run_stage(
            run_id,
            "implement",
            lambda _state: implementation,
            lambda _artifact, _state: review,
        )
        return run_id, report

    def _preview(self, run_id, called):
        return self.store.run_stage(
            run_id,
            "preview",
            lambda _state: called.append("produce") or {"preview": True},
            lambda _artifact, _state: _review("preview"),
        )

    def test_high_risk_requires_two_independent_reviews_and_explicit_plan(self):
        run_id, _report = self._build_run(band="high")
        state = self.store.load(run_id)
        self.assertEqual(Store.risk_approval_status(state), "pending")
        self.assertEqual(
            [item["verdict"] for item in state["reviews"]["implement"]["change_risk_reviews"]],
            ["PASS", "PASS"],
        )
        with self.assertRaisesRegex(StateError, "requires current change-risk approval"):
            self.store.get_artifact(run_id, "implement")
        with self.assertRaisesRegex(StateError, "rollback plan"):
            self.store.approve_stage(run_id, "implement")
        for invalid in ("", "short", "A rollback plan with control.\x1b[31mVerify health."):
            with self.subTest(invalid=invalid), self.assertRaises(StateError):
                self.store.approve_stage(
                    run_id, "implement", rollback_plan=invalid
                )

        called = []
        with self.assertRaisesRegex(StateError, "approval is not current"):
            self._preview(run_id, called)
        self.assertEqual(called, [])
        self.assertEqual(self.store.load(run_id)["stages"]["preview"]["attempts"], 0)

        self.store.require_operator_approval(run_id, "implement")
        approved = self.store.approve_stage(
            run_id, "implement", rollback_plan=ROLLBACK_PLAN
        )
        self.assertEqual(Store.risk_approval_status(approved), "approved")
        self.assertEqual(
            Store.operator_approval_status(approved, "implement"), "approved"
        )
        stored = approved["risk_approvals"]["implement"]
        self.assertEqual(
            stored["rollback_plan_sha256"], hashlib.sha256(ROLLBACK_PLAN.encode()).hexdigest()
        )
        self.assertNotIn("rollback_plan", stored)
        self.assertEqual(self.store.get_artifact(run_id, "implement")["change_risk"]["band"], "high")

        called = []
        self._preview(run_id, called)
        self.assertEqual(called, ["produce"])

    def test_resumed_run_with_legacy_risk_reports(self):
        for version in (1, 2):
            for band, prior in (("low", "not_required"), ("medium", "not_required"),
                                ("high", "pending"), ("high", "approved")):
                with self.subTest(version=version, band=band, prior=prior):
                    self._assert_legacy_resume(version, band, prior)

    def _assert_legacy_resume(self, version, band, prior):
        # Simulate the old validity rule only while writing the saved run.
        with patch.object(risk, "REPORT_SCHEMA_VERSION", version), patch.object(
            risk, "_band_may_have_risen", lambda _report: False
        ):
            run_id, report = self._build_run(band=band)
            self.assertEqual(report["schema_version"], version)
            if prior == "approved":
                self.store.approve_stage(run_id, "implement", rollback_plan=ROLLBACK_PLAN)
            saved = self.store.load(run_id)
            self.assertEqual(Store.change_risk_assessment(saved)["status"], "valid")
            self.assertEqual(Store.risk_approval_status(saved), prior)

        # Loading the original record must not grant permission to resume it.
        state = self.store.load(run_id)
        self.assertEqual(state["stages"]["implement"]["artifact"]["change_risk"], report)
        called = []
        if band == "low":
            self.assertEqual(Store.change_risk_assessment(state)["status"], "valid")
            self.assertEqual(Store.risk_approval_status(state), "not_required")
            self._preview(run_id, called)
            self.assertEqual(called, ["produce"])
            return

        self.assertEqual(Store.change_risk_assessment(state)["status"], "invalid")
        self.assertEqual(Store.risk_approval_status(state), "invalid")
        with self.assertRaisesRegex(workflow.WorkflowError, "does not match"):
            workflow._validated_change_risk_chain(state)
        with self.assertRaisesRegex(StateError, r"not current \(invalid\)"):
            self._preview(run_id, called)
        self.assertEqual(called, [])
        with self.assertRaisesRegex(StateError, r"not current \(invalid\)"):
            self.store.approve_stage(run_id, "implement")
        with self.assertRaisesRegex(StateError, "rollback plan is accepted only"):
            self.store.approve_stage(run_id, "implement", rollback_plan=ROLLBACK_PLAN)
        stopped = self.store.load(run_id)
        self.assertEqual(stopped["stages"]["preview"]["attempts"], 0)
        self.assertEqual(stopped["risk_approvals"], saved["risk_approvals"])
        self.assertEqual(Store.risk_approval_status(stopped), "invalid")

    def test_unknown_can_be_approved_but_unresolved_coverage_still_blocks_preview(self):
        run_id, _report = self._build_run(band="unknown")
        approved = self.store.approve_stage(
            run_id, "implement", rollback_plan=ROLLBACK_PLAN
        )
        self.assertEqual(Store.risk_approval_status(approved), "approved")
        with self.assertRaisesRegex(StateError, "coverage is unresolved"):
            Store.require_current_change_risk_approval(approved)
        called = []
        with self.assertRaisesRegex(StateError, "coverage is unresolved"):
            self._preview(run_id, called)
        self.assertEqual(called, [])
        self.assertEqual(self.store.load(run_id)["stages"]["preview"]["attempts"], 0)

    def test_missing_or_worker_colliding_review_metadata_cannot_approve(self):
        run_id, _report = self._build_run(band="high", with_review_records=False)
        self.assertEqual(Store.risk_approval_status(self.store.load(run_id)), "review_required")
        with self.assertRaisesRegex(StateError, "Two independent"):
            self.store.approve_stage(
                run_id, "implement", rollback_plan=ROLLBACK_PLAN
            )
        called = []
        with self.assertRaisesRegex(StateError, "review_required"):
            self._preview(run_id, called)
        self.assertEqual(called, [])
        self.assertEqual(self.store.load(run_id)["stages"]["preview"]["attempts"], 0)

    def test_legacy_unassessed_implement_is_readable_but_cannot_resume(self):
        run_id, _report = self._build_run(band="low")
        with contextlib.closing(self.store._connect(run_id)) as db:
            db.execute("BEGIN IMMEDIATE")
            state = self.store._read_state(db, run_id)
            state["stages"]["implement"]["artifact"].pop("change_risk")
            implement_record = state["stages"]["implement"]
            implement_record["artifact_sha256"] = _digest(implement_record["artifact"])
            implement_record["history"][-1]["artifact_sha256"] = implement_record[
                "artifact_sha256"
            ]
            implement_record["history"][-1]["artifact_stable_sha256"] = _stable_artifact_digest(
                implement_record["artifact"]
            )
            self.store._write_state(db, state)
            db.commit()
        status_state = self.store.load_status(run_id)
        self.assertEqual(status_state["stages"]["implement"]["status"], "passed")
        self.assertEqual(Store.risk_approval_status(status_state), "not_assessed")
        called = []
        with self.assertRaisesRegex(StateError, "not_assessed"):
            self._preview(run_id, called)
        self.assertEqual(called, [])
        self.assertEqual(self.store.load_status(run_id)["stages"]["preview"]["attempts"], 0)

    def test_optional_low_risk_approval_keeps_existing_gate(self):
        run_id, _report = self._build_run(band="low")
        self.assertEqual(Store.risk_approval_status(self.store.load(run_id)), "not_required")
        self.store.require_operator_approval(run_id, "implement")
        with self.assertRaisesRegex(StateError, "operator approval"):
            self.store.get_artifact(run_id, "implement")
        approved = self.store.approve_stage(run_id, "implement")
        self.assertEqual(Store.operator_approval_status(approved, "implement"), "approved")
        self.assertNotIn("implement", approved["risk_approvals"])

    def test_cli_accepts_stdin_for_private_bounded_rollback_text(self):
        args = cli.build_parser().parse_args(
            [
                "approval",
                "approve",
                "--repo",
                ".",
                "--run",
                "0" * 32,
                "--stage",
                "implement",
                "--rollback-plan",
                "-",
            ]
        )
        self.assertEqual(args.rollback_plan, "-")

    def test_actual_cli_status_reports_safe_change_risk_next_actions(self):
        run_id = "4" * 32
        cases = (
            (
                "explicit rollback approval is required before preview",
                "pending",
                "change_risk_approval_required",
            ),
            (
                "two independent change-risk reviews are required before approval",
                "review_required",
                "change_risk_review_required",
            ),
            (
                "change-risk coverage is unresolved; operator approval cannot waive it",
                "approved",
                "change_risk_coverage_unresolved",
            ),
            (
                "change-risk approval is stale for the current implement chain",
                "stale",
                "change_risk_approval_stale",
            ),
            (
                "a validated change-risk assessment is required before preview",
                "not_assessed",
                "change_risk_assessment_required",
            ),
            (
                "the change-risk assessment is invalid",
                "invalid",
                "change_risk_assessment_invalid",
            ),
        )

        class StatusFactory:
            def __init__(self, result):
                self.result = result

            def status(self, _run_id):
                return self.result

        for reason, approval_status, expected_reason in cases:
            with self.subTest(reason=expected_reason):
                result = {
                    "run_id": run_id,
                    "revision": REVISION,
                    "stages": {
                        "implement": {
                            "status": "passed",
                            "attempts": 1,
                            "change_risk": {
                                "status": "not_assessed" if approval_status == "not_assessed" else "invalid" if approval_status == "invalid" else "valid",
                                "band": "unknown" if expected_reason == "change_risk_coverage_unresolved" else "high",
                                "reasons": ["analysis_coverage_incomplete"] if expected_reason == "change_risk_coverage_unresolved" else ["business_logic_change"],
                                "details": "freeform-secret-sentinel",
                                "omissions": (
                                    [
                                        {
                                            "reason": "analysis_coverage_incomplete",
                                            "count": 1,
                                            "paths": ["src/unresolved_consumer.pl"],
                                            "paths_truncated": False,
                                        }
                                    ]
                                    if expected_reason == "change_risk_coverage_unresolved"
                                    else []
                                ),
                            },
                            "change_risk_approval": {
                                "status": approval_status,
                                "rollback_plan": "freeform-secret-sentinel",
                            },
                        },
                        "preview": {"status": "pending", "attempts": 0},
                    },
                    "stop_gate": {
                        "stage": "preview",
                        "status": "pending",
                        "reason": reason,
                        "next_action": "freeform-secret-sentinel",
                    },
                }
                stdout = io.StringIO()
                stderr = io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    result_code = cli.main(
                        ["status", "--repo", str(self.cli_repo), "--run", run_id],
                        factory_factory=lambda _repo, _agents, _recipe: StatusFactory(result),
                    )
                self.assertEqual(result_code, 0, stderr.getvalue())
                payload = json.loads(stdout.getvalue())
                gate = payload["status"]["stop_gate"]
                self.assertEqual(gate["reason"], expected_reason)
                self.assertIsInstance(gate.get("next_action"), str)
                self.assertLessEqual(len(gate["next_action"]), 1_024)
                self.assertNotIn("question", gate["next_action"].casefold())
                if expected_reason == "change_risk_approval_required":
                    self.assertIn("human gate", gate["next_action"])
                    self.assertIn("interactive terminal", gate["next_action"])
                    self.assertIn(f"--run {run_id}", gate["next_action"])
                    self.assertIn("--rollback-plan -", gate["next_action"])
                    self.assertIn("--recipe <RECIPE_PATH>", gate["next_action"])
                if expected_reason == "change_risk_coverage_unresolved":
                    self.assertIn("cannot waive", gate["next_action"])
                    omissions = payload["status"]["stages"]["implement"]["change_risk"]["omissions"]
                    self.assertEqual(omissions[0]["paths"], ["src/unresolved_consumer.pl"])
                self.assertNotIn("freeform-secret-sentinel", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
