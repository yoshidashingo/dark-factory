"""Core recovery classification and fresh-run lineage tests."""

from __future__ import annotations

import hashlib
import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from factory import cli, preview, risk, self_host, sources, workflow
from factory.agents import AgentTimeoutError
from factory.sources import Repository
from factory.state import StateError, Store
from factory.workflow import Factory, WorkflowError


IMAGE_ID = "sha256:" + "d" * 64
DIAGNOSTIC_ID = "missing_expected_field"
CHECK_ID = "candidate-contract"
ISSUE = {
    "number": 61,
    "title": "Synthetic recovery fixture",
    "body": "A complete synthetic issue used only by this isolated test.",
    "url": "https://github.com/example/recovery/issues/61",
    "state": "open",
    "repository": "example/recovery",
}
RECIPE = {
    "version": 1,
    "image": IMAGE_ID,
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
            "id": CHECK_ID,
            "category": "acceptance",
            "description": "Synthetic configured condition check.",
            "argv": ["python3", "-I", "-c", "pass"],
            "baseline_mode": "compare",
            "diagnostic_ids": [DIAGNOSTIC_ID],
        },
        {
            "id": "static-condition",
            "category": "static",
            "description": "Synthetic static check.",
            "argv": ["python3", "-I", "-c", "pass"],
        },
        {
            "id": "red-team-condition",
            "category": "red_team",
            "description": "Synthetic red-team check.",
            "argv": ["python3", "-I", "-c", "pass"],
        },
    ],
}


class _Agents:
    def respond(self, *_args):
        raise AssertionError("Synthetic fixture must not call an agent")


class _ScopedGrant:
    def __init__(self, record):
        self._record = record
        self.base_revision = record["base_revision"]
        self.issue = record["issue"]
        self.issue_sha256 = record["issue_sha256"]
        self.paths = tuple(record["paths"])
        self.runner_sha256 = record["runner_sha256"]
        self.recipe_sha256 = record["recipe_sha256"]
        self.image_id = record["image_id"]

    def record(self):
        return dict(self._record)

    def check(self, _repo, revision):
        if revision != self.base_revision:
            raise self_host.SelfHostError("Synthetic grant revision mismatch")


class VerificationRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.snapshot_root = self.root / "snapshots"
        snapshot_root_patch = patch(
            "factory.workflow._default_snapshot_root", return_value=self.snapshot_root
        )
        snapshot_root_patch.start()
        self.addCleanup(snapshot_root_patch.stop)
        self.repo_root = self.root / "repo"
        self.repo_root.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "recovery@example.invalid")
        self.git("config", "user.name", "Recovery Fixture")
        (self.repo_root / "README.md").write_text("synthetic fixture\n", encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-qm", "synthetic recovery base")
        self.repo = Repository(self.repo_root)
        self.factory = Factory(self.repo, _Agents(), RECIPE)
        # Recovery classification is exercised after verification execution;
        # authorization details have independent runtime-auth coverage.
        self.factory._preview_authentication = lambda *_args, **_kwargs: True
        self.run_id = self.factory.new_run()
        self.factory.store.bind_issue(self.run_id, ISSUE)
        self.snapshot = self.factory._snapshot_parent(self.run_id) / "snapshot"
        self.snapshot.mkdir()
        (self.snapshot / "README.md").write_text("pinned preview bytes\n", encoding="utf-8")
        tree = self.git("rev-parse", "HEAD^{tree}")
        self.candidate_commit = self.git("commit-tree", tree, "-p", self.repo.revision, "-m", "candidate")
        self.preview_artifact = self._preview_artifact()
        self._seed_through_preview()

    def _cli_status(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(
                ["status", "--repo", str(self.repo.root), "--run", self.run_id],
                factory_factory=lambda *_args: self.factory,
            )
        return code, stdout.getvalue(), stderr.getvalue()

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo_root), *args],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()

    def _risk_seed(self):
        analysis = sources.analyze(self.repo, self.repo.revision)
        analysis.update(
            {
                "path_validation": sources.validate_committed_paths(
                    self.repo, self.repo.revision
                ),
                "producer": {"kind": "deterministic_source", "operation": "analyze"},
            }
        )
        graph = sources.build_graph(analysis)
        graph["producer"] = {
            "kind": "deterministic_source",
            "operation": "build_graph",
        }
        edits = [{"path": "README.md", "content": "synthetic candidate\n"}]
        graph_digest = workflow._canonical_digest(graph)
        edit_digest = workflow._canonical_digest(edits)
        change_risk = risk.assess_change_risk(
            graph,
            analysis,
            edits,
            repo=self.repo,
            base_revision=self.repo.revision,
            graph_digest=graph_digest,
            edit_digest=edit_digest,
            recipe_digest=self.factory.recipe_digest,
        )
        implementation = {
            "summary": "Synthetic documentation-only implementation.",
            "base_revision": self.repo.revision,
            "graph_digest": graph_digest,
            "edit_digest": edit_digest,
            "recipe_digest": self.factory.recipe_digest,
            "change_risk": change_risk,
            "edits": edits,
            "validation": [
                {
                    "path": "README.md",
                    "mode": "100644",
                    "size": len(edits[0]["content"].encode("utf-8")),
                    "sha256": hashlib.sha256(
                        edits[0]["content"].encode("utf-8")
                    ).hexdigest(),
                }
            ],
        }
        return analysis, graph, implementation

    def _preview_artifact(self, *, recipe=None, image_id=IMAGE_ID):
        manifest = workflow._snapshot_manifest(self.snapshot)
        configured = preview.normalize_recipe(recipe or RECIPE)
        _analysis, _graph, implementation = self._risk_seed()
        change_risk = implementation["change_risk"]
        return {
            "revision": self.repo.revision,
            "branch": f"factory/{self.run_id}",
            "commit": self.candidate_commit,
            "recipe": configured,
            "recipe_digest": workflow._canonical_digest(configured),
            "change_risk_digest": risk.change_risk_digest(change_risk),
            "regression_check_ids": risk.required_regression_check_ids(
                configured, change_risk
            ),
            "snapshot_path": str(self.snapshot),
            "snapshot_manifest": manifest,
            "snapshot_digest": workflow._canonical_digest(manifest),
            "health": {"status": "healthy", "image_id": image_id},
        }

    def _seed_through_preview(self, *, self_host_record=None):
        if self_host_record is not None:
            self.factory.store.bind_issue(self.run_id, ISSUE, self_host=self_host_record)
        analysis, graph, implementation = self._risk_seed()
        artifacts = {
            "analyze": analysis,
            "graph": graph,
            "requirements": {
                "summary": "Synthetic recovery fixture requirements.",
                "requirements": [
                    {
                        "id": "REQ-001",
                        "text": "Preserve the synthetic recovery fixture.",
                        "source": "issue",
                        "evidence_paths": ["README.md"],
                    }
                ],
                "open_questions": [],
            },
            "spec": {
                "stage": "spec",
                "recipe_digest": self.factory.recipe_digest,
                "acceptance_mapping_status": "evaluated",
                "configured_acceptance_check_ids": [CHECK_ID],
                "criteria": [
                    {
                        "id": "AC-001",
                        "requirement_id": "REQ-001",
                        "check_ids": [CHECK_ID],
                    }
                ],
            },
            "implement": implementation,
            "preview": self.preview_artifact,
        }
        artifacts["spec"]["acceptance_plan_sha256"] = (
            workflow.spec_acceptance_plan_digest(
                artifacts["spec"], artifacts["requirements"]
            )
        )
        for stage, artifact in artifacts.items():
            self.factory.store.run_stage(
                self.run_id,
                stage,
                lambda _state, artifact=artifact: artifact,
                lambda _artifact, _state, stage=stage: {
                    "verdict": "PASS",
                    "session_id": f"review-{stage}",
                    "evidence": ["synthetic fixture evidence"],
                    "checks": [],
                },
                **({"self_host": self_host_record} if self_host_record else {}),
            )

    def _candidate_check(self, *, correlated=True, diagnostic=True, baseline_passed=True):
        runtime_recipe = preview.normalize_recipe(dict(RECIPE, image=IMAGE_ID))
        selected = [item for item in runtime_recipe["checks"] if item.get("baseline_mode") == "compare"]
        baseline_recipe = preview.normalize_recipe(dict(runtime_recipe, checks=selected))
        return {
            "id": f"test:{CHECK_ID}",
            "category": "acceptance",
            "passed": False,
            "exit_code": 1,
            "comparison_status": "baseline_only_pass" if baseline_passed else "both_failed",
            "baseline_passed": baseline_passed,
            "baseline_base_revision": self.repo.revision,
            "baseline_candidate_commit": self.candidate_commit if correlated else "e" * 40,
            "candidate_snapshot_digest": self.preview_artifact["snapshot_digest"],
            "baseline_snapshot_digest": "b" * 64,
            "baseline_recipe_digest": self.preview_artifact["recipe_digest"],
            "comparison_image_id": IMAGE_ID,
            "candidate_runtime_recipe_sha256": workflow._canonical_digest(runtime_recipe),
            "baseline_runtime_recipe_sha256": workflow._canonical_digest(baseline_recipe),
            "diagnostic_status": "reported" if diagnostic else "absent",
            "diagnostic_id": DIAGNOSTIC_ID if diagnostic else "no_diagnostic",
        }

    def _block_verify(self, *, check=None, reviewer="PASS"):
        check = check or self._candidate_check()
        scope = self.factory._scope_record()
        review = {
            "verdict": "BLOCK",
            "reviewer_verdict": reviewer,
            "checks_verdict": "BLOCK",
            "stop_source": "both" if reviewer == "BLOCK" else "deterministic_only",
            "reason_code": "failed_check",
            "session_id": "review-verify",
            "evidence": ["synthetic verification review"],
            "checks": [check],
            "feedback_ids": [check["id"]] if reviewer == "PASS" else [],
            "reviewer_feedback_ids": [],
        }
        with self.assertRaises(StateError):
            self.factory.store.run_stage(
                self.run_id,
                "verify",
                lambda _state: {"synthetic": "failed verification artifact"},
                lambda _artifact, _state: review,
                **({"self_host": scope} if scope is not None else {}),
            )

    def _failed_verify(self, exc):
        scope = self.factory._scope_record()
        with self.assertRaises(StateError):
            self.factory.store.run_stage(
                self.run_id,
                "verify",
                lambda _state: (_ for _ in ()).throw(exc),
                lambda _artifact, _state: {},
                **({"self_host": scope} if scope is not None else {}),
            )

    def test_active_run_status_omits_recovery_advice_and_lineage(self):
        status = self.factory.status(self.run_id)
        self.assertNotIn("verification_recovery", status)
        self.assertNotIn("recovery", status)

    def test_candidate_regression_classification_and_fresh_lineage(self):
        self._block_verify()
        before = self.factory.store.load(self.run_id)
        status = self.factory.status(self.run_id)
        self.assertEqual(
            status["verification_recovery"],
            {
                "classification": "candidate_revision_required",
                "reason_code": "candidate_regression",
                "candidate_commit": self.candidate_commit,
                "check_id": CHECK_ID,
            },
        )
        code, stdout, stderr = self._cli_status()
        self.assertEqual(code, 0, stderr)
        cli_status = json.loads(stdout)["status"]
        self.assertEqual(
            cli_status["stop_gate"]["reason"],
            "verification_candidate_revision_required",
        )
        self.assertIn("next_action", cli_status["stop_gate"])
        self.assertIn("--recover-from <RUN_ID>", cli_status["stop_gate"]["next_action"])
        self.assertIn("--allow-model-data", cli_status["stop_gate"]["next_action"])
        self.assertNotIn("factory ", cli_status["stop_gate"]["next_action"])
        new_run = self.factory.new_run(recovery_from=self.run_id)
        after = self.factory.store.load(self.run_id)
        derived = self.factory.store.load(new_run)
        latest = before["stages"]["verify"]["history"][-1]
        self.assertEqual(after, before)
        self.assertEqual(derived["issue"], None)
        self.assertEqual(derived["reviews"], {})
        self.assertEqual(derived["checks"], {})
        self.assertEqual(derived["evidence"], [])
        self.assertTrue(all(item["status"] == "pending" for item in derived["stages"].values()))
        self.assertEqual(
            derived["recovery"],
            {
                "from_run": self.run_id,
                "classification": "candidate_revision_required",
                "reason_code": "candidate_regression",
                "candidate_commit": self.candidate_commit,
                "verify_artifact_sha256": latest["artifact_sha256"],
                "verify_review_sha256": latest["review_sha256"],
                "snapshot_digest": self.preview_artifact["snapshot_digest"],
                "recipe_digest": self.preview_artifact["recipe_digest"],
                "image_id": IMAGE_ID,
            },
        )
        self.assertEqual(self.factory.status(new_run)["recovery"], derived["recovery"])

    def test_only_typed_preview_failure_is_retry_environment(self):
        with patch(
            "factory.workflow.preview.deployment",
            side_effect=preview.PreviewError("synthetic local startup failure"),
        ):
            with self.assertRaises(StateError):
                self.factory.run_stage(self.run_id, "verify")
        status = self.factory.status(self.run_id)["verification_recovery"]
        self.assertEqual(status["classification"], "retry_environment")
        self.assertEqual(status["reason_code"], "temporary_environment_failure")
        self.assertEqual(status["failure_class"], "preview_start_failed")
        code, stdout, stderr = self._cli_status()
        self.assertEqual(code, 0, stderr)
        cli_status = json.loads(stdout)["status"]
        self.assertEqual(cli_status["stop_gate"]["reason"], "verification_retry_environment")
        self.assertIn("--run <RUN_ID>", cli_status["stop_gate"]["next_action"])
        self.assertIn("--allow-model-data", cli_status["stop_gate"]["next_action"])
        self.assertNotIn("factory ", cli_status["stop_gate"]["next_action"])
        self._failed_verify(AgentTimeoutError("synthetic bounded reviewer timeout"))
        status = self.factory.status(self.run_id)["verification_recovery"]
        self.assertEqual(status["classification"], "retry_environment")
        self.assertEqual(status["failure_class"], "model_timeout")

    def test_unverified_exit_and_uncorrelated_or_unconfigured_evidence_stay_unknown(self):
        cases = (
            self._candidate_check(diagnostic=False),
            self._candidate_check(correlated=False),
            self._candidate_check(baseline_passed=False),
        )
        for check in cases:
            with self.subTest(check=check["diagnostic_status"], commit=check["baseline_candidate_commit"]):
                local = self._new_isolated_fixture()
                local._block_verify(check=check)
                self.assertEqual(
                    local.factory.status(local.run_id)["verification_recovery"],
                    {
                        "classification": "unknown",
                        "reason_code": "insufficient_verification_evidence",
                    },
                )
                local.temporary.cleanup()

    def _new_isolated_fixture(self):
        other = object.__new__(type(self))
        unittest.TestCase.__init__(other)
        other.setUp()
        return other

    def test_recovery_rejects_untyped_unknown_and_reviewer_only_evidence(self):
        untyped = workflow.WorkflowError("same exit without typed environment evidence")
        self._failed_verify(untyped)
        self.assertEqual(
            self.factory.status(self.run_id)["verification_recovery"]["classification"],
            "unknown",
        )

        local = self._new_isolated_fixture()
        # A reviewer block with deterministic PASS cannot be produced by the
        # normal review contract from this failed row, so use an uncorroborated
        # exit-only check and assert the classifier stays fail-closed.
        local._block_verify(check=self._candidate_check(diagnostic=False), reviewer="BLOCK")
        self.assertEqual(
            local.factory.status(local.run_id)["verification_recovery"]["classification"],
            "unknown",
        )
        local.temporary.cleanup()

    def _scope_record(self, *, paths=("README.md",)):
        return {
            "schema_version": 1,
            "repo_sha256": "1" * 64,
            "grant_sha256": "2" * 64,
            "base_revision": self.repo.revision,
            "issue": "example/recovery#61",
            "issue_sha256": self_host.issue_digest(ISSUE, self.repo.revision),
            "paths": list(paths),
            "runner_sha256": "3" * 64,
            "recipe_sha256": self_host.recipe_digest(RECIPE),
            "image_id": IMAGE_ID,
        }

    def test_scoped_recovery_requires_matching_live_binding_and_retains_scope(self):
        unscoped_source = self.run_id
        record = self._scope_record()
        scoped = Factory(self.repo, _Agents(), RECIPE, self_host=_ScopedGrant(record))
        self.factory = scoped
        self.run_id = scoped.new_run()
        self.snapshot = self.root / "snapshot-scoped"
        self.snapshot.mkdir()
        (self.snapshot / "README.md").write_text("scoped snapshot\n", encoding="utf-8")
        tree = self.git("rev-parse", "HEAD^{tree}")
        self.candidate_commit = self.git("commit-tree", tree, "-p", self.repo.revision, "-m", "scoped candidate")
        self.preview_artifact = self._preview_artifact()
        self._seed_through_preview(self_host_record=record)
        self._block_verify()
        derived = scoped.new_run(recovery_from=self.run_id)
        state = scoped.store.load(derived)
        self.assertEqual(state["self_host_scope"], record)
        self.assertIsNone(state["issue"])

        mismatched_record = self._scope_record(paths=("other.txt",))
        mismatched = Factory(self.repo, _Agents(), RECIPE, self_host=_ScopedGrant(mismatched_record))
        with self.assertRaises(WorkflowError):
            mismatched.new_run(recovery_from=self.run_id)
        with self.assertRaises(WorkflowError):
            scoped.new_run(recovery_from=unscoped_source)
        without_grant = Factory(self.repo, _Agents(), RECIPE)
        with self.assertRaises(WorkflowError):
            without_grant.new_run(recovery_from=self.run_id)

    def test_same_run_recipe_snapshot_and_image_drift_stop_before_deployment(self):
        for kind in ("recipe", "snapshot", "image"):
            with self.subTest(kind=kind):
                local = self._new_isolated_fixture()
                if kind == "snapshot":
                    (local.snapshot / "README.md").write_text("changed after approval\n", encoding="utf-8")
                    factory = local.factory
                else:
                    changed = dict(RECIPE)
                    changed["checks"] = [dict(item) for item in RECIPE["checks"]]
                    if kind == "recipe":
                        changed["health_path"] = "/changed"
                    else:
                        changed["image"] = "sha256:" + "e" * 64
                    factory = Factory(local.repo, _Agents(), changed)
                with patch("factory.workflow.preview.deployment") as deployment:
                    with self.assertRaises(StateError):
                        factory.run_stage(local.run_id, "verify")
                    deployment.assert_not_called()
                local.temporary.cleanup()

    def test_store_rejects_untrusted_recovery_metadata(self):
        bad = {
            "from_run": "a" * 32,
            "classification": "candidate_revision_required",
            "reason_code": "caller supplied reason",
            "candidate_commit": self.candidate_commit,
            "verify_artifact_sha256": "a" * 64,
            "verify_review_sha256": "b" * 64,
            "snapshot_digest": "c" * 64,
            "recipe_digest": "d" * 64,
            "image_id": IMAGE_ID,
        }
        with self.assertRaises(StateError):
            Store(self.repo.state_dir).create(self.repo.revision, recovery=bad)


if __name__ == "__main__":
    unittest.main()
